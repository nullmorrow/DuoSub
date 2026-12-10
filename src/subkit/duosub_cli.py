"""Queries, delivery and guarded edits of saved DuoSub projects."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from subprocess import CalledProcessError, TimeoutExpired
from tempfile import NamedTemporaryFile
from time import perf_counter

from .ass.timefmt import cs_to_ass
from .core import instance
from .core.backups import DIFF_LABELS, diff_documents, list_backups, same_document_content
from .core.changeset import (PASSING_STATUSES, ChangesetError, apply_changes, apply_changes_with_report,
                             changeset_backup_label, check_changes, episode_styles, member_time_sources,
                             parse_changeset, unavailable_change, validate_dependency_episodes)
from .core.delivery import export_inputs_sha, export_season, manifest_hash as _manifest_hash
from .core.direction_fonts import backup_font_settings, font_name
from .core.editor_text import editing_text
from .core.history_backfill import (
    episode_report_lines, load_attribution, load_backfill_changesets, plan_backfill, report_lines,
    unknown_attribution_backups, write_backfill,
)
from .core.ops import Editor
from .core.readonly import ReadOnlyEpisode as _QueryEpisode, ReadOnlyProject as _QueryProject
from .core.render_check import DIRECTIONS, KINDS, RenderCheckError, RenderCheckSettings, check_episode
from .core.render_origin import SOURCE_TAGS_OFF, effect_from_source, run_source
from .core.suggest import RULES as SUGGEST_RULES, suggest
from .core.suggestions import (VERDICT_LABELS, VERDICT_NAMES, SuggestionMatch, SuggestionMatcher,
                               episode_selector, load_suggestions)
from .core.terms import TERMS_PATH, check_terms, load_terms, term_issue_text
from .core.text_history import BEFORE_HISTORY_LABEL, VersionEntry, _now, _record, history_writer, text_stamp
from .core.text_origin import is_tracked
from .core.time_input import parse_time
from .core.version_info import version_info
from .core.workspace import (DOCUMENT_FILE, EPISODE_FILE, FORMAT_PROJECT, PROJECT_FILE, Episode,
                             episode_key, select_episode_entries as _episodes)
from .model.serialize import document_from_json, read_json
from .model.validate import Report, check_integrity
from .proc import KillableRun


_HISTORY_FILE = "history.jsonl"
_LANE_LABELS = {"original": "原文", "translation": "译文"}


def _source_texts(episode, member):
    # A full text replacement can retain its original event as rendering context.
    refs = dict.fromkeys((run_source(member, run), run.e if run.src is not None else run.render_e)
                         for run in member.runs)
    texts = []
    for sid, index in refs:
        source = episode.sources.get(sid)
        if source is not None and index is not None and 0 <= index < len(source.events):
            texts.append(source.event(index).text)
    return texts


def _saved_history(episode):
    return episode.text_history if (episode.dir / _HISTORY_FILE).exists() else None


def _text_versions(history, mid):
    return [record for record in history.versions(mid) if record.get("type") == "text"]


def _writer_label(writer: str, backfilled: bool) -> str:
    return f"{writer}（回填）" if backfilled else writer


def _query_writer(history, member):
    state = history.mark_state(member) if history is not None else None
    label = None
    if state == "before_history":
        label = BEFORE_HISTORY_LABEL
    elif state is not None:
        record = history.explaining_record(member) or {}
        label = _writer_label(history_writer(record), record.get("backfilled", False))
    return {"state": state, "label": label}


def _group_record(episode, row, group, history):
    doc = episode.document
    start, end = doc.group_time(group)
    # A piece hidden by the user is recorded as a comment before/after its member.
    hidden = {}
    for cid in group.comments:
        comment = doc.comments[cid]
        if comment.kind == "user_hidden":
            mid = comment.position.get("before") or comment.position.get("after")
            hidden[mid] = hidden.get(mid, 0) + 1
    members = []
    for member in doc.members_of(group):
        sources = _source_texts(episode, member)
        stamp = member.extra.get("text_src")
        members.append({
            "id": member.id, "lane": member.lane, "lang": member.lang, "role": member.role,
            "style": member.style, "layer": member.layer, "start": member.start, "end": member.end,
            "time_src": member_time_sources(member), "pos_src": member.extra.get("pos_src"),
            "text_src": stamp if isinstance(stamp, dict) else None,
            "writer": _query_writer(history, member),
            # Same count as the source panel and `history`: version 0, the earliest entry and every record.
            "versions": len(history.version_list(member, doc, episode.sources, include_prehistory=True))
            if history is not None and history.has_version_history else None,
            "text": editing_text(member),
            "source": sources[0] if len(sources) == 1 else sources or None, "effect": member.effect,
            "effect_from_source": effect_from_source(member, episode.sources), "overrides": member.overrides,
            "source_tags_off": bool(member.extra.get(SOURCE_TAGS_OFF)), "hidden": hidden.get(member.id, 0),
        })
    return {
        "episode": episode.id, "row": row, "group": group.id, "kind": group.kind, "state": group.state,
        "start": start, "end": end, "time_text": f"{cs_to_ass((start + 5) // 10)}–{cs_to_ass((end + 5) // 10)}",
        "members": members,
    }


def _matches(episode, args):
    doc = episode.document
    if args.row is not None:
        group = doc.groups[args.row - 1] if doc is not None and args.row <= len(doc.groups) else None
        if args.group is not None and (group is None or group.id != args.group):
            raise ValueError("行号和组 ID 对不上")
        if group is not None:
            yield args.row, group
        return
    if doc is None:
        return
    if args.group is not None or args.member is not None:
        member = doc.members.get(args.member)
        gid = member.group if member is not None else args.group
        if gid is not None:
            try:
                index = doc.group_index(gid)
            except KeyError:
                return
            yield index + 1, doc.groups[index]
        return
    for row, group in enumerate(doc.groups, 1):
        if args.time is not None:
            start, end = doc.group_time(group)
            if start <= args.time < end:
                yield row, group
        elif any(args.search in editing_text(member)
                 or any(args.search in text for text in _source_texts(episode, member))
                 for member in doc.members_of(group)):
            yield row, group


def _query(args):
    project = _QueryProject.open(args.project)
    records = []
    for entry in _episodes(project, args.episode):
        episode = _QueryEpisode.open(project, project.root / entry["path"])
        results = []
        for row, group in _matches(episode, args):
            if not results:
                history = _saved_history(episode)
            results.append(_group_record(episode, row, group, history))
            if args.search is not None and len(records) + len(results) == args.limit:
                break
        if results and not args.no_export:
            ass, report = episode.build_export(zh_direction=args.direction)
            lines = {record["group"]: [] for record in results}
            for event, owner in zip(ass.events, report.owners, strict=True):
                gid = owner.get("group")
                if gid in lines:
                    lines[gid].append(event.to_line(ass.event_format))
            for record in results:
                record["export"] = lines[record["group"]]
        records.extend(results)
        if args.search is not None and len(records) == args.limit:
            break
    if not records:
        raise ValueError("找不到匹配的字幕组")
    return records


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _print_group(record):
    print(f"{record['episode']} 第 {record['row']} 行 · {record['group']} · {record['time_text']}"
          f" · {record['kind']} / {record['state']}")
    for member in record["members"]:
        lane = _LANE_LABELS.get(member["lane"], member["lane"])
        stamp = (member["text_src"] or {}).get("by") or "无"
        writer = member["writer"]["label"] or "无"
        versions = f"共 {member['versions']} 版" if member["versions"] is not None else "无修改历史"
        print(f"  {lane} {member['lang']} · {member['id']} · {member['role']} · {member['style']}"
              f" · 图层 {member['layer']} · {member['start']}–{member['end']} ms")
        print(f"    编辑文字 {_json(member['text'])}")
        print(f"    来源原文 {_json(member['source'])}")
        print(f"    时间来源 {_json(member['time_src'])} · 位置来源 {_json(member['pos_src'])}"
              f" · 文字来源 {stamp} · 写入方 {writer} · {versions}"
              f" · 隐藏片段 {member['hidden']} · 覆盖项 {_json(member['overrides'])}")
        print(f"    特效 {_json(member['effect'])} · 沿用来源特效 {_json(member['effect_from_source'])}"
              f" · 不用原字幕特效 {_json(member['source_tags_off'])}")
    if "export" in record:
        print("  导出 ASS")
        for line in record["export"]:
            print(f"    {line}")


def _print_history_line(line):
    print(line.replace("\r", r"\r").replace("\n", r"\n"))


def _history(args):
    project = _QueryProject.open(args.project)
    entry, = _episodes(project, args.episode)
    episode = _QueryEpisode.open(project, _status_path(project.root, entry["path"]))
    if episode.id != entry["id"]:
        raise ValueError(f"集索引和集文件的 ID 对不上：{episode.id}")
    doc = episode.document
    if doc is None or args.row > len(doc.groups):
        raise ValueError("找不到匹配的字幕组")
    group = doc.groups[args.row - 1]
    members = [member for member in doc.members_of(group)
               if is_tracked(doc, member) and (args.member is None or member.id == args.member)]
    if args.member is not None and not members:
        raise ValueError(f"这一行找不到可查修改历史的成员：{args.member}")

    history = episode.text_history
    if not args.json and not history.has_history_file:
        print("这一集还没有修改历史")
        return 0

    reports = []
    for member in members:
        entries = history.version_list(member, doc, episode.sources, include_prehistory=True)
        suggestions = history.suggestions_for(member, entries) if history.has_suggestions else {}
        if args.json:
            reports.append({
                "id": member.id, "lane": member.lane, "records": _text_versions(history, member.id),
                "versions": [_history_version(entry) for entry in entries],
                "suggestions": [record for found in suggestions.values() for record in found],
            })
            continue
        lane = _LANE_LABELS.get(member.lane, member.lane)
        print(f"  {lane} {member.lang} · {member.id}")
        for index, entry in enumerate(entries):
            _print_history_version(entry)
            for suggestion in suggestions.get(index, ()):
                _print_history_suggestion(suggestion)
    if args.json:
        print(_json({"episode": episode.id, "row": args.row, "members": reports}))
    return 0


def _history_version(entry: VersionEntry) -> dict:
    return {
        "number": entry.number, "record_id": entry.record_id, "writer": entry.writer, "text": entry.text,
        "backfilled": entry.backfilled, "evidence": entry.evidence, "batch": entry.batch_label,
        "reason": entry.reason, "at": entry.at, "span": entry.span, "note": entry.note, "undone": entry.undone,
    }


def _print_history_version(entry: VersionEntry):
    fields = [f"第 {entry.number} 版", _writer_label(entry.writer, entry.backfilled)]
    if entry.record_id is not None:
        when = entry.span if entry.backfilled else (entry.at or "")[5:16].replace("T", " ")
        fields.extend((entry.batch_label or "-", entry.reason or "-", when or "-"))
    fields.append(entry.text or "")
    if entry.note:
        fields.append(entry.note)
    _print_history_line("    " + " · ".join(fields))


def _print_history_suggestion(record):
    verdict = record["verdict"]
    fields = (VERDICT_LABELS[verdict], record.get("author"), record["batch"], record.get("reason"),
              f"裁定：{VERDICT_NAMES[verdict]}", record.get("decided_by"), record.get("verdict_reason"), record["text"])
    _print_history_line("      " + " · ".join(field for field in fields if field))


def _suggestion_import_report(args, results, written):
    counts = Counter(result.status for result in results)
    totals = {status: counts[status] for status in ("matched", "duplicate", "unmatched", "conflict")}
    if args.json:
        report = {"entries": [result.report() for result in results], "total": totals}
        if args.write:
            report["written"] = written
        print(_json(report))
        return
    for result in results:
        prefix = f"{result.episode} {result.member} · "
        if result.status == "matched":
            verdict = VERDICT_NAMES[result.record["verdict"]]
            detail = f"对上第 {result.version} 版 · {verdict}"
        elif result.status == "duplicate":
            detail = "已导入过"
        else:
            detail = f"对不上：{result.reason}"
        _print_history_line(prefix + detail)
        for entry in result.versions:
            _print_history_line(f"  第 {entry.number} 版：{entry.text or ''}")
    unmatched = totals["unmatched"] + totals["conflict"]
    print(f"合计：对上 {totals['matched']}，已导入过 {totals['duplicate']}，对不上 {unmatched}")
    if args.write:
        print(f"已写入 {written} 条建议")


def _history_import_suggestions(args, locks):
    file = load_suggestions(args.file)
    if args.write:
        _require_project_closed(locks, args.project, episodes=())
    project = _QueryProject.open(args.project)
    selectors, entries = {}, {}
    for item in file.entries:
        selector = episode_selector(item)
        if selector not in selectors:
            try:
                entry, = _episodes(project, selector)
            except ValueError:
                selectors[selector] = None
            else:
                eid = entry["id"]
                entries[eid] = entry
                selectors[selector] = eid
    episode_ids = tuple(entries)
    if args.write:
        _require_project_closed(locks, project.root, episodes=episode_ids)

    loaded, paths = {}, set()
    root = project.root.resolve()
    filename = str(file.path.relative_to(root) if file.path.is_relative_to(root) else file.path)
    at = _now()
    for eid, entry in entries.items():
        path = _apply_paths(project, entry, writing=args.write)
        resolved = path.resolve()
        if resolved in paths:
            raise ValueError("多集指向同一目录")
        paths.add(resolved)
        original = _episode_files(path) if args.write and (path / DOCUMENT_FILE).is_file() else None
        episode = _QueryEpisode.open(project, path)
        if episode.id != eid:
            raise ValueError(f"集索引和集文件的 ID 对不上：{episode.id}")
        if args.write and episode.document is not None and original is None:
            raise ValueError("核对后集文件已变化，请重新试跑")
        block = _record("suggestion_import", at, file=filename, sha256=file.sha256, batch=file.batch, count=0)
        loaded[eid] = SuggestionMatcher(episode), original, [block]

    results = []
    for item in file.entries:
        selector = episode_selector(item)
        eid = selectors[selector]
        if eid is None:
            mid = item.get("member")
            result = SuggestionMatch(selector, mid if isinstance(mid, str) else "", reason=f"找不到集 {selector}")
        else:
            matcher, _, block = loaded[eid]
            result = matcher.match(item, at, block[0]["id"])
            if result.record is not None:
                block.append(result.record)
        results.append(result)

    written, attempted = 0, []
    if args.write:
        _require_project_closed(locks, project.root, episodes=episode_ids)
        try:
            for matcher, original, block in loaded.values():
                if len(block) == 1:
                    continue
                episode = matcher.episode
                _check_episode_files(episode.dir, original)
                count = len(block) - 1
                header = block[0]
                header.update(count=count, batch=header["batch"] or block[1]["batch"])
                attempted.append((episode.id, episode.dir, {_HISTORY_FILE: original[_HISTORY_FILE]}))
                matcher.history.append_block(block)
                written += count
        except Exception as exc:
            errors = _rollback_episode_files(attempted)
            message = "建议写入失败" if errors else "建议写入失败，已撤回本次历史文件改动"
            raise ValueError(" · ".join([message, f"{episode.id}：{exc}", *errors])) from exc

    _suggestion_import_report(args, results, written)
    return 0


def _backfill_report(args, plans, skipped_changesets, written, unknown_backups):
    if args.json:
        episodes = [{
            "episode": plan.episode,
            "intervals": [{"label": item.label, "matched": item.matched, "unmatched": item.unmatched}
                          for item in plan.intervals],
            "before_oldest": len(plan.before_oldest),
            "skipped_backups": [asdict(item) for item in plan.skipped_backups],
        } for plan in plans]
        for episode, plan in zip(episodes, plans, strict=True):
            if plan.created or args.attribution:
                episode["created"] = plan.created
            if args.attribution:
                episode["attribution"] = asdict(plan.attribution)
        total = {
            "matched": sum(item["matched"] for ep in episodes for item in ep["intervals"]),
            "unmatched": sum(item["unmatched"] for ep in episodes for item in ep["intervals"]),
            "before_oldest": sum(ep["before_oldest"] for ep in episodes),
        }
        created = sum(plan.created for plan in plans)
        if created or args.attribution:
            total["created"] = created
        report = {"episodes": episodes, "total": total,
                  "skipped_changesets": [asdict(item) for item in skipped_changesets]}
        if args.attribution:
            report["unknown_backups"] = unknown_backups
            report["written_attributions"] = sum(plan.written_attributions for plan in plans)
        if args.write:
            report["written"] = written
        print(_json(report))
        return

    # Keep skipped-file diagnostics in the same positions when the streams are merged.
    lines = iter(report_lines(plans, written if args.write else None, unknown_backups=unknown_backups))
    for plan in plans:
        for _ in episode_report_lines(plan):
            print(next(lines))
        for item in plan.skipped_backups:
            print(f"{plan.episode} 跳过备份 {item.path}：{item.reason}", file=sys.stderr)
    for item in skipped_changesets:
        print(f"跳过变更单 {item.path}：{item.reason}", file=sys.stderr)
    for line in lines:
        print(line)


def _history_backfill(args, locks):
    manifests = [load_attribution(path) for path in args.attribution]
    if args.write:
        _require_project_closed(locks, args.project, episodes=())
    project = _QueryProject.open(args.project)
    entries = _episodes(project, args.episode)
    episode_ids = tuple(entry["id"] for entry in entries)
    if args.write:
        _require_project_closed(locks, project.root, episodes=episode_ids)

    changesets = load_backfill_changesets(args.changesets)
    prepared = []
    paths = set()
    for entry in entries:
        path = _apply_paths(project, entry, writing=args.write)
        resolved = path.resolve()
        if resolved in paths:
            raise ValueError("多集指向同一目录")
        paths.add(resolved)
        original = _episode_files(path) if args.write and (path / DOCUMENT_FILE).is_file() else None
        episode = _QueryEpisode.open(project, path)
        if episode.id != entry["id"]:
            raise ValueError(f"集索引和集文件的 ID 对不上：{episode.id}")
        if args.write and episode.document is not None and original is None:
            raise ValueError("核对后集文件已变化，请重新试跑")
        prepared.append((episode, plan_backfill(episode, changesets, manifests), original))

    written, attempted = 0, []
    if args.write:
        _require_project_closed(locks, project.root, episodes=episode_ids)
        try:
            for episode, plan, original in prepared:
                if not plan.has_records:
                    continue
                _check_episode_files(episode.dir, original)
                attempted.append((episode.id, episode.dir, {_HISTORY_FILE: original[_HISTORY_FILE]}))
                written += write_backfill(episode, plan)
        except Exception as exc:
            errors = _rollback_episode_files(attempted)
            message = "回填写入失败" if errors else "回填写入失败，已撤回本次历史文件改动"
            raise ValueError(" · ".join([message, f"{episode.id}：{exc}", *errors])) from exc

    plans = [plan for _, plan, _ in prepared]
    _backfill_report(args, plans, changesets.skipped, written, unknown_attribution_backups(manifests, plans))
    return 0


def _status_object(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} 应为 JSON 对象")
    return value


def _status_path(root, relative):
    if not isinstance(relative, str) or not relative:
        raise ValueError(f"无效的相对路径：{relative!r}")
    path = Path(relative)
    if path.anchor or ".." in path.parts:
        raise ValueError(f"无效的相对路径：{relative!r}")
    return root / path


def _file_status(path, expected):
    expected = _manifest_hash(expected, path)
    try:
        if path.is_file():
            with path.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            return "same" if actual == expected else "changed"
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        # An open project can remove or replace files while status is running.
        return "missing"
    return "missing"


def _print_status(record):
    labels = {"same": "相同", "changed": "有变化", "missing": "缺失", "not_in_manifest": "清单未收录"}
    print(f"{record['episode']} · 工程{labels[record['project']]}")
    for path in record["shared"]:
        print(f"  共用文件有变化 · {path}")
    for path, state in record["ass"].items():
        print(f"  成品{labels[state]} · {path}")


def _status(args):
    project_file = args.project / PROJECT_FILE
    # Read the exact bytes once for both the project index and its hash. Opening
    # a Project or Episode also loads resources that status does not need.
    project_bytes = project_file.read_bytes()
    project = _status_object(json.loads(project_bytes.decode("utf-8")), project_file)
    if project.get("format") != FORMAT_PROJECT:
        raise ValueError(f"{args.project} 不是双语字幕工坊工程")
    entries = project.get("episodes", [])
    if not isinstance(entries, list):
        raise ValueError(f"{project_file} 的 episodes 应为列表")

    manifest = _status_object(read_json(args.manifest), args.manifest)
    shared_hashes = _status_object(manifest.get("project"), "清单 project")
    templates = _status_object(shared_hashes.get("templates"), "清单 project.templates")
    episodes = _status_object(manifest.get("episodes"), "清单 episodes")
    shared = []
    if hashlib.sha256(project_bytes).hexdigest() != _manifest_hash(shared_hashes.get(PROJECT_FILE), PROJECT_FILE):
        shared.append(PROJECT_FILE)
    shared.extend(path for path, expected in templates.items()
                  if _file_status(_status_path(args.project, path), expected) != "same")

    # Also check delivered files from episodes since removed from the project.
    ass_statuses = {}
    for eid, entry in episodes.items():
        ass = _status_object(_status_object(entry, eid).get("ass"), f"清单 {eid}.ass")
        ass_statuses[eid] = {
            path: _file_status(_status_path(args.manifest.parent, path),
                               _status_object(metadata, path).get("sha256"))
            for path, metadata in ass.items()
        }

    records = {}
    export_project = _QueryProject(args.project, project)
    for entry in entries:
        entry = _status_object(entry, "工程集索引")
        eid = entry.get("id")
        if not isinstance(eid, str) or not eid or eid in records:
            raise ValueError(f"无效或重复的工程集号：{eid!r}")
        folder = _status_path(args.project, entry.get("path"))
        if eid in episodes:
            states = [_file_status(folder / name, episodes[eid].get(name)) for name in (DOCUMENT_FILE, EPISODE_FILE)]
            state = "missing" if "missing" in states else "changed" if "changed" in states else "same"
        else:
            state = "not_in_manifest"
        newer = bool(shared) or state != "same"
        if eid in episodes and "export_inputs_sha" in episodes[eid]:
            expected = _manifest_hash(episodes[eid]["export_inputs_sha"], f"{eid}.export_inputs_sha")
            try:
                episode = _QueryEpisode.open(export_project, folder) if state != "missing" else None
                newer = episode is None or episode.document is None or export_inputs_sha(episode) != expected
            except (FileNotFoundError, NotADirectoryError):
                newer = True
        records[eid] = {
            "episode": eid, "project": state, "shared": shared,
            "ass": ass_statuses.get(eid, {}), "newer": newer,
        }

    # Episodes whose own files changed; shared changes are counted apart because they touch every episode.
    changed_episodes = (sum(record["project"] != "same" for record in records.values())
                        + len(episodes.keys() - records.keys()))
    changed_ass = sum(state != "same" for ass in ass_statuses.values() for state in ass.values())
    info = version_info()
    for record in records.values():
        if args.human:
            _print_status(record)
        else:
            print(_json(record))
    shared_note = "" if any("export_inputs_sha" in entry for entry in episodes.values()) else "（影响所有集）"
    newer_count = sum(record["newer"] for record in records.values())
    print(f"# {newer_count} 集需要重新导出 · {changed_episodes} 集本集文件有变化"
          f" · {len(shared)} 份共用文件有变化{shared_note} · {changed_ass} 份成品不一致"
          f" · DuoSub {info['app']} (source_sha {info['source_sha']})")
    return int(bool(shared or changed_episodes or changed_ass or newer_count))


def _export(args):
    info = version_info()
    try:
        project = _QueryProject.open(args.project)
        selected = {entry["id"] for selector in (args.episode or [None]) for entry in _episodes(project, selector)}
        code, records = export_season(project, selected, args.out, embed_fonts=not args.no_embed_fonts,
                                      overwrite_modified=args.overwrite_modified, info=info)
    except (OSError, ValueError, KeyError) as exc:
        print(f"# 导出失败 · {str(exc).splitlines()[0] if str(exc) else type(exc).__name__} · 版本 {_json(info)}")
        return 2
    for record in records:
        print(_json(asdict(record)))
    counts = Counter(record.status for record in records)
    summary = " · ".join(f"{counts[key]} 份{label}" for key, label in
                         (("written", "已写入"), ("unchanged", "相同"), ("refused", "被拒绝"), ("error", "出错"))
                         if counts[key])
    print(f"# {summary} · 版本 {_json(info)}")
    return code


def _require_new_output(path):
    if path is not None and (path.exists() or path.is_symlink()):
        raise ValueError(f"输出文件已存在：{path}")


def _write_suggestions(path, changes, label):
    if path is None or not changes:
        return ""
    payload = {"format": "duosub-changeset", "format_version": 1, "label": label, "changes": changes}
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        stream = path.open("x", encoding="utf-8", newline="\n")
    except FileExistsError as exc:
        raise ValueError(f"输出文件已存在：{path}") from exc
    try:
        with stream:
            stream.write(content)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return f" · 已写入 {path}"


def _suggest(args):
    _require_new_output(args.out)
    if args.label is not None and not args.label.strip():
        raise ValueError("变更单标签不能为空")
    project = _QueryProject.open(args.project)
    selected = {entry["id"] for selector in (args.episode or [None]) for entry in _episodes(project, selector)}
    result = suggest(project, selected, rules=args.rules)
    label = args.label or datetime.now().strftime("规则建议-%Y%m%d-%H%M%S")
    written = _write_suggestions(args.out, result.changes, label)
    counts = Counter()
    for entry in result.changes:
        rule = entry["id"].partition("-")[0]
        counts[rule] += 1
        print(_json({"kind": "change", "rule": rule, **entry}))
    for note in result.notes:
        print(_json(note))
    info = version_info()
    print(f"# 建议 {len(result.changes)} 条（top {counts['top']} · alt {counts['alt']} · flicker {counts['flicker']}）"
          f"· 提示 {len(result.notes)} 条{written} · DuoSub {info['app']} (source_sha {info['source_sha']})")
    return int(bool(result.changes or result.notes))


def _signs_region(value):
    if value == "band":
        return None
    if value == "full":
        return (0, 0, 1, 1)
    try:
        x0, y0, x1, y1 = map(float, value.split(","))
        from .core.hardsub import HEIGHT, WIDTH

        if (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1
                and round(WIDTH * x1) - round(WIDTH * x0) >= 2
                and round(HEIGHT * y1) - round(HEIGHT * y0) >= 2):
            return x0, y0, x1, y1
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("--region 须为 band、full 或至少 2×2 像素的归一化矩形 x0,y0,x1,y1")


def _signs(args):
    from .core.hardsub import DetectionSettings, ffmpeg_path, suggest_signs

    _require_new_output(args.out)
    project = _QueryProject.open(args.project)
    root = project.root.resolve()
    for output in (args.out, args.images):
        if output is not None and output.resolve().is_relative_to(root):
            raise ValueError(f"输出路径须在工程外：{output}")
    entry, = _episodes(project, args.episode)
    episode = _QueryEpisode.open(project, _status_path(project.root, entry["path"]))
    if episode.id != entry["id"]:
        raise ValueError(f"集索引和集文件的 ID 对不上：{episode.id}")
    ffmpeg = ffmpeg_path(project.root, episode_key(entry)[0])
    runner = KillableRun()
    try:
        changes, notes, not_found = suggest_signs(episode, args.group or (), region=args.region,
                                       settings=DetectionSettings(fade=args.fade), skip_hand_set=args.all,
                                       images=args.images, ffmpeg=ffmpeg, runner=runner)
    except CalledProcessError as exc:
        message = exc.stderr.decode("utf-8", errors="replace").strip().splitlines() if exc.stderr else []
        raise ValueError(f"FFmpeg 无法读取或测量画面（退出码 {exc.returncode}）"
                         + (f" · {message[-1]}" if message else "")) from exc
    finally:
        runner.cancel()
    written = _write_suggestions(args.out, changes, datetime.now().strftime("画面字对齐-%Y%m%d-%H%M%S"))
    for record in (*changes, *notes):
        print(_json(record))
    missing = f" · {not_found} 个时间端附近没找到片中文字" if not_found else ""
    print(f"# 建议 {len(changes)} 条 · 提示 {len(notes)} 条{missing}{written} · DuoSub {version_info()['app']}")
    return int(bool(changes))


def _terms(args):
    project = _QueryProject.open(args.project)
    path = project.root / TERMS_PATH
    table = load_terms(path)
    if table is None:
        raise ValueError(f"没有术语表：{path}")
    entries = _episodes(project, None)
    if args.episode:
        selected = {entry["id"] for selector in args.episode for entry in _episodes(project, selector)}
        entries = [entry for entry in entries if entry["id"] in selected]

    def documents():
        for entry in entries:
            episode = _QueryEpisode.open(project, project.root / entry["path"])
            yield episode.id, episode.document

    issues, summaries = check_terms(table, documents())
    for issue in issues:
        if args.human:
            print(f"{issue['episode']} 第 {issue['row']} 行 · {issue['group']} · "
                  f"{issue['time']}：{term_issue_text(issue)}")
        else:
            print(_json({"kind": "term", **issue}))
    for summary in summaries:
        if args.human:
            ja = "／".join(summary["ja"])
            print(f"{ja} · 出现 {summary['total']} 组 · 一致 {summary['consistent']} 组"
                  f" · 不一致 {summary['inconsistent']} 组")
        else:
            print(_json({"kind": "term_summary", **summary}))
    count = sum(summary["inconsistent"] > 0 for summary in summaries)
    info = version_info()
    print(f"# {len(issues)} 处不一致（涉及 {count} 条术语）· 术语表 {len(table)} 条"
          f" · DuoSub {info['app']} (source_sha {info['source_sha']})")
    return int(bool(issues))


def _require_project_closed(locks, root, *, episodes):
    held = instance.held_project_lock(root)
    lock = instance.require_project_closed(root, episodes=episodes)
    if held is not lock:
        locks.add(lock)


class _ApplyEpisode(_QueryEpisode):
    # Opening uses saved coordinates, just like query. Only an explicit
    # Episode.save() may persist metadata.
    save_meta = Episode.save_meta

    def save(self, *, record_coordinates=True):
        if not record_coordinates:
            return super().save(record_coordinates=False)
        # Absent coordinates describe the configured canvas on open. Record
        # that canvas without probing or reinterpreting stored positions.
        if "coordinate_playres" not in self.document.extra:
            self.document.extra["coordinate_playres"] = list(self.settings()["playres"])
        super().save()


@contextmanager
def _episode_editor(episode, doc, *, writing):
    editor = Editor(doc, episode.sources, reading_engine_factory=episode.reading_engine)
    history = episode.text_history if writing else None
    if history is not None:
        history.attach(editor)
    try:
        yield editor
    finally:
        if history is not None:
            history.detach()


def _apply_paths(project, entry, *, writing):
    path = _status_path(project.root, entry["path"])
    if writing:
        root = project.root.resolve()
        for relative in (Path(), Path(DOCUMENT_FILE), Path(EPISODE_FILE), Path(_HISTORY_FILE),
                         Path("journal/backups")):
            target = path / relative
            if target.resolve() != root / target.relative_to(project.root):
                raise ValueError(f"集 {entry['id']} 的写入路径经过重定向：{target}")
        if path.resolve() == root:
            raise ValueError(f"集 {entry['id']} 的目录不能是工程根目录")
    return path


def _apply_report(args, records, backups, saved, *, error=None, rolled_back=True, manual_overwrites=0):
    for record in records:
        if args.human:
            print(f"{record['episode']} 第 {record['row'] or '?'} 行 · {record['group']} · "
                  f"{record['id']} / {record['field']} · {record['status']} · "
                  f"期望 {_json(record['expected'])} · 当前 {_json(record['current'])} · 新值 {_json(record['new'])}"
                  + (f" · {record['message']}" if record["message"] else "")
                  + (f" · {record['reason']}" if record.get("reason") else ""))
        else:
            print(_json(record))
    failures = sum(row["status"] not in PASSING_STATUSES for row in records)
    info = version_info()
    if error:
        summary = f"写入失败，{'已撤回本次文件改动' if rolled_back else '回滚未完成'} · {error}"
    elif failures:
        summary = f"{len(records)} 个字段中有 {failures} 个未通过，未写入"
    elif args.write:
        summary = f"已写入 {len(saved)} 集 · {_json(saved)}"
    else:
        summary = f"试跑通过 · {len(records)} 个字段"
    if args.write:
        summary += f" · 备份 {_json(backups)}"
    footer = f"# {summary} · 版本 {_json(info)}"
    if args.write and not args.human:
        footer += f" · {_json({'manual_overwrites': manual_overwrites})}"
    print(footer)
    if args.write and args.human and manual_overwrites:
        print(f"{manual_overwrites} 行覆盖了手改")


def _episode_files(path):
    files = {name: (path / name).read_bytes() for name in (DOCUMENT_FILE, EPISODE_FILE)}
    try:
        files[_HISTORY_FILE] = (path / _HISTORY_FILE).read_bytes()
    except FileNotFoundError:
        files[_HISTORY_FILE] = None
    return files


def _check_episode_files(path, original):
    if _episode_files(path) != original:
        raise ValueError("核对后集文件已变化，请重新试跑")


def _backup_episode(episode, original, label, *, before_copy=None):
    _check_episode_files(episode.dir, original)
    backup = episode.backup(label) if before_copy is None else episode.backup(label, before_copy=before_copy)
    if backup.read_bytes() != original[DOCUMENT_FILE]:
        raise ValueError("备份与已核对的文档不符，请重新试跑")
    return backup


def _restore_file(path, value):
    if value is None:
        path.unlink(missing_ok=True)
        return
    try:
        if path.read_bytes() == value:
            return
    except FileNotFoundError:
        pass
    stream = NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _rollback_episode_files(attempted):
    # A save can flush history and replace the document before episode metadata is written.
    errors = []
    for eid, path, original in reversed(attempted):
        for name, value in original.items():
            try:
                _restore_file(path / name, value)
            except OSError as exc:
                errors.append(f"{eid} {name}：{exc}")
    return errors


def _apply(args, locks):
    if args.write:
        # Hold the project index steady while resolving episode aliases.
        _require_project_closed(locks, args.project, episodes=())
    raw = args.changeset.read_bytes()
    changeset = parse_changeset(raw.decode("utf-8"))
    changeset_sha = hashlib.sha256(raw).hexdigest() if args.write else None
    project = _QueryProject.open(args.project)
    batches = {}
    resolved = []
    for change in changeset.changes:
        try:
            entry, = _episodes(project, change.episode)
        except ValueError as exc:
            resolved.append((None, change, str(exc)))
            continue
        eid = entry["id"]
        batches.setdefault(eid, (entry, []))[1].append(change)
        resolved.append((eid, change, None))
    validate_dependency_episodes(changeset, {change.episode: eid for eid, change, _ in resolved})
    episode_ids = tuple(batches)
    if args.write:
        _require_project_closed(locks, project.root, episodes=episode_ids)

    records_by_change = {}
    loaded = {}
    prepared = {}
    paths = set()
    for eid, (entry, changes) in batches.items():
        try:
            path = _apply_paths(project, entry, writing=args.write)
            if path.resolve() in paths:
                raise ValueError("多集指向同一目录")
            paths.add(path.resolve())
            original = _episode_files(path) if args.write else None
            episode = _ApplyEpisode.open(project, path)
            if episode.id != eid:
                raise ValueError(f"集索引和集文件的 ID 对不上：{episode.id}")
            if episode.document is None:
                raise ValueError("该集没有已保存的文档")
            styles = episode_styles(episode) if any("style" in change.values for change in changes) else None
            configured = episode.settings().get("merge", {}).get("styles")
            history = _saved_history(episode) if any(
                "text" in change.values and text_stamp(episode.document.members.get(change.member)).get("by") == "manual"
                for change in changes
            ) else None
            loaded[eid] = (episode, original, styles, configured)
        except (OSError, ValueError, KeyError) as exc:
            for change in changes:
                records_by_change[id(change)] = unavailable_change(change, str(exc), episode=eid)
            continue
        if any(change.requires for change in changes):
            # This editor produces the staged document that will be saved on success.
            with _episode_editor(episode, deepcopy(episode.document), writing=args.write) as scratch:
                rows, written = apply_changes_with_report(
                    scratch, changes, label=changeset.label, episode=eid, styles=styles, role_styles=configured,
                    history=history, changeset=changeset, changeset_sha=changeset_sha,
                )
                prepared[eid] = (scratch.doc, written, len(scratch.manual_overwrites))
        else:
            rows = check_changes(episode.document, changes, episode=eid, styles=styles, history=history)
        offset = 0
        for change in changes:
            end = offset + len(change.expect.keys() | change.values.keys())
            records_by_change[id(change)] = rows[offset:end]
            offset = end
    records = [row for eid, change, error in resolved
               for row in (unavailable_change(change, error) if eid is None else records_by_change[id(change)])]
    backups = {}
    saved = []
    if any(row["status"] not in PASSING_STATUSES for row in records):
        _apply_report(args, records, backups, saved)
        return 1

    backup_label = changeset_backup_label(changeset.label)
    manual_overwrites = 0
    attempted = []
    eid = None
    try:
        if args.write:
            for eid, (episode, original, _styles, _configured) in loaded.items():
                backups[eid] = str(_backup_episode(episode, original, backup_label))
            # A refused recheck releases the lock. Check before any episode
            # is saved so a refusal cannot leave a partially written batch.
            _require_project_closed(locks, project.root, episodes=episode_ids)
        for eid, (episode, original, styles, configured) in loaded.items():
            changes = batches[eid][1]
            if eid in prepared:
                if not args.write:
                    continue
                # The staged document passed every wave before any backups were created.
                episode.document, written, overwrites = prepared[eid]
            else:
                doc = episode.document if args.write else deepcopy(episode.document)
                with _episode_editor(episode, doc, writing=args.write) as editor:
                    written = apply_changes(editor, changes, label=changeset.label, styles=styles, role_styles=configured,
                                            changeset=changeset, changeset_sha=changeset_sha)
                    overwrites = len(editor.manual_overwrites)
            if args.write:
                _check_episode_files(episode.dir, original)
                attempted.append((eid, episode.dir, original))
                episode.save()
                saved.append(eid)
                manual_overwrites += overwrites
                for change in batches[eid][1]:
                    for record in records_by_change[id(change)]:
                        key = (record["group"], record["member"], record["field"])
                        if key in written:
                            record["new"] = written[key]
    except (instance.ProjectBusy, instance.ProjectUnknown):
        raise
    except Exception as exc:
        errors = _rollback_episode_files(attempted)
        if isinstance(exc, ChangesetError):
            for record in records:
                if record["episode"] == eid and record["id"] == exc.change_id and record["field"] == exc.field:
                    record.update(status="error", message=exc.detail)
                    break
        if args.write:
            error = f"{eid or '变更单'}：{exc}"
            if errors:
                error += " · " + " · ".join(errors)
            _apply_report(args, records, backups, saved, error=error, rolled_back=not errors)
            return 2
        if not isinstance(exc, ChangesetError):
            raise
        _apply_report(args, records, backups, saved)
        return 1

    _apply_report(args, records, backups, saved, manual_overwrites=manual_overwrites)
    return 0


def _backups(args):
    project = _QueryProject.open(args.project)
    entry, = _episodes(project, args.episode)
    backups = list_backups(_apply_paths(project, entry, writing=False))
    for backup in backups:
        stamp = backup.time.isoformat(timespec="seconds")
        if args.human:
            print(f"{stamp} · {backup.label} · {backup.name}")
        else:
            print(_json({"episode": entry["id"], "path": str(backup.path), "name": backup.name,
                         "time": stamp, "label": backup.label}))
    summary = f"{len(backups)} 份备份" if backups else "这一集还没有备份"
    print(f"# {entry['id']} · {summary} · 版本 {_json(version_info())}")
    return 0


def _restore_report(args, eid, backup, diff, result):
    statuses = {"added": "新增", "removed": "删除", "changed": "改动"}
    for status, status_label in statuses.items():
        for row in getattr(diff, status):
            if args.human:
                categories = "、".join(DIFF_LABELS[name] for name in row.categories)
                print(f"{eid} 第 {row.row} 行 · {row.start} ms · {row.group} · {categories or status_label}"
                      f" · 现在 {_json(row.current)} → 备份 {_json(row.backup)}")
            else:
                print(_json({"episode": eid, "status": status, **asdict(row)}))
    counts = "、".join(f"{DIFF_LABELS[name]} {count}" for name, count in diff.category_counts().items() if count)
    detail = f"新增 {len(diff.added)} 组、删除 {len(diff.removed)} 组、改动 {len(diff.changed)} 组"
    if counts:
        detail += f"（{counts}）"
    if diff.document_fields:
        fields = {"karaoke": "卡拉 OK", "tombstones": "删除记录", "rules": "规则", "extra": "文档附加信息", "order": "组顺序"}
        detail += " · 文档变化 " + "、".join(fields[name] for name in diff.document_fields)
    print(f"# {eid} · {result} · 相对备份 {backup.name}，当前{detail} · 版本 {_json(version_info())}")


def _same_restore_content(current, target):
    # Restore keeps the current stamp for unchanged text and assigns a fresh one
    # for changed text. A snapshot's historical stamp cannot affect this comparison.
    def without_stamps(doc):
        return replace(doc, members={
            mid: replace(member, extra={key: value for key, value in member.extra.items() if key != "text_src"})
            if "text_src" in member.extra else member
            for mid, member in doc.members.items()
        })

    return same_document_content(without_stamps(current), without_stamps(target))


def _restore(args, locks):
    if args.write:
        _require_project_closed(locks, args.project, episodes=())
    project = _QueryProject.open(args.project)
    entry, = _episodes(project, args.episode)
    episode_ids = (entry["id"],)
    if args.write:
        _require_project_closed(locks, project.root, episodes=episode_ids)
    path = _apply_paths(project, entry, writing=args.write)
    backup = next((item for item in list_backups(path) if item.name == args.backup), None)
    if backup is None:
        raise ValueError(f"这一集找不到备份：{args.backup}")
    if backup.path.resolve() != path.resolve() / backup.path.relative_to(path):
        raise ValueError(f"备份路径经过重定向：{backup.name}")
    if not (path / DOCUMENT_FILE).is_file():
        raise ValueError("该集没有已保存的文档")
    original = _episode_files(path)
    try:
        episode = _ApplyEpisode.open(project, path)
        current = document_from_json(json.loads(original[DOCUMENT_FILE]))
        data = _status_object(read_json(backup.path), backup.name)
        if not isinstance(data.get("groups"), list) or not isinstance(data.get("members"), dict):
            raise ValueError("备份缺少有效的字幕组或成员")
        target = document_from_json(data)
        if any(eid != entry["id"] for eid in (episode.id, current.episode, target.episode)):
            raise ValueError("集索引、当前文档或备份的集号对不上")
        integrity = Report()
        check_integrity(target, episode.sources, integrity)
        if integrity.errors:
            raise ValueError(f"备份文档有错误（{integrity.summary()}）：{integrity.errors[0].message}")
    except (AttributeError, TypeError) as exc:
        raise ValueError(f"无法读取文档：{exc}") from exc
    diff = diff_documents(current, target)
    result = "试跑"
    if args.write:
        if _same_restore_content(current, target):
            result = "文档内容相同，未写入"
        else:
            saved_backup = _backup_episode(episode, original, "还原前")
            episode.document = current
            with _episode_editor(episode, current, writing=True) as editor:
                editor.restore_document(target)
            _require_project_closed(locks, project.root, episodes=episode_ids)
            _check_episode_files(path, original)
            try:
                episode.save(record_coordinates=False)
            except Exception as exc:
                errors = _rollback_episode_files([(episode.id, path, original)])
                result = "还原失败，已撤回本次文件改动" if not errors else "还原失败，回滚未完成"
                error = " · ".join([str(exc), *errors])
                _restore_report(args, episode.id, backup, diff, f"{result} · {error} · 还原前备份 {_json(str(saved_backup))}")
                return 2
            result = f"已从备份还原 · 还原前备份 {_json(str(saved_backup))}"
    _restore_report(args, episode.id, backup, diff, result)
    return 0


def _check_kinds(value):
    kinds = {kind.strip() for kind in value.split(",")}
    if unknown := kinds.difference(KINDS):
        raise argparse.ArgumentTypeError(f"未知的渲染检查项：{', '.join(repr(kind) for kind in sorted(unknown))}")
    return kinds


def _positive_float(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("需要大于 0 的有限数值")
    return number


def _check(args):
    started = perf_counter()
    project = _QueryProject.open(args.project)
    if args.episode:
        selected = {entry["id"] for selector in args.episode for entry in _episodes(project, selector)}
        entries = [entry for entry in _episodes(project, None) if entry["id"] in selected]
    else:
        entries = _episodes(project, None)
    directions = DIRECTIONS if args.direction == "both" else (args.direction,)
    settings = RenderCheckSettings(cps_zh=args.cps_zh, min_duration_ms=args.min_duration)
    counts = Counter()
    severities = Counter()
    episodes = 0
    for entry in entries:
        episode = _QueryEpisode.open(project, _status_path(project.root, entry["path"]))
        if episode.document is None:
            if args.episode:
                raise ValueError(f"{episode.id} 没有已保存的文档")
            continue
        for issue in check_episode(episode, directions=directions, kinds=args.only, settings=settings):
            counts[issue.kind] += 1
            severities[issue.severity] += 1
            if args.human:
                direction = {None: "", "traditional": " · 繁体", "simplified": " · 简体"}[issue.direction]
                time_text = cs_to_ass(issue.start // 10)
                lanes = issue.detail.get("lanes", {})
                labels = [label for lane, label in (("translation", "译文"), ("original", "原文")) if lane in lanes]
                suffix = f"（{'、'.join(labels)}）" if len(labels) == 2 else ""
                print(f"{issue.episode} 第 {issue.row} 行 · {time_text} · {issue.group}"
                      f" · {issue.kind}{direction} · {issue.summary}{suffix}")
            else:
                print(_json(asdict(issue)))
        episodes += 1

    info = version_info()
    tally = "，".join(f"{kind} {counts[kind]}" for kind in KINDS if counts[kind])
    print(f"# {episodes} 集 · {counts.total()} 个问题" + (f"（{tally}）" if tally else "")
          + f" · error {severities['error']}，warn {severities['warn']}"
          + f" · 耗时 {perf_counter() - started:.2f} 秒 · DuoSub {info['app']} (source_sha {info['source_sha']})")
    return int(bool(counts))


def _save_direction_fonts(project, path, original, setting, locks):
    _require_project_closed(locks, project.root, episodes=())
    if path.resolve() != path or path.read_bytes() != original:
        raise ValueError("核对后工程设置位置或内容已变化，请重新试跑")
    backup = backup_font_settings(path, original)
    _require_project_closed(locks, project.root, episodes=())
    try:
        if path.resolve() != path or path.read_bytes() != original:
            raise ValueError("备份后工程设置已变化，请重新试跑")
        project.save()
        saved = read_json(path)
        if saved.get("template", {}).get("direction_fonts", {}) != setting:
            raise ValueError("保存后的字体设置与预期不符")
    except (OSError, ValueError) as exc:
        raise ValueError(f"{exc} · 工程设置备份：{backup}") from exc
    return backup


def _fonts(args, locks):
    changing = bool(args.map or args.fallback is not None or args.clear)
    if changing and args.direction is None:
        raise ValueError("修改字体设置需要 --direction")
    if args.write and not changing:
        raise ValueError("--write 需要 --map、--fallback 或 --clear")
    if args.clear and (args.map or args.fallback is not None):
        raise ValueError("--clear 不能和 --map 或 --fallback 一起使用")
    if args.write:
        _require_project_closed(locks, args.project, episodes=())
    path = args.project.resolve() / PROJECT_FILE
    original = path.read_bytes()
    data = _status_object(json.loads(original.decode("utf-8")), path)
    if data.get("format") != FORMAT_PROJECT or int(data.get("format_version", 0)) > 1:
        raise ValueError("需要本程序支持的双语字幕工坊工程")
    template = _status_object(data["template"], "工程模板")
    current = _status_object(template.get("direction_fonts", {}), "输出方向换字体")
    if not changing:
        scheme = template.get("scheme", {})
        fonts = scheme.get("fonts")
        if isinstance(fonts, str):
            from .templates import font_set

            preset = font_set(fonts)
            fonts = {"cn_hans": preset.cn_hans, "cn_hant": preset.cn_hant}
        fonts = fonts or {}
        hans, hant = fonts.get("cn_hans", "").strip(), fonts.get("cn_hant", "").strip()
        suggestion = {"simplified": {"map": {hant: hans}}} if hans and hant and hans.casefold() != hant.casefold() else {}
        print(_json({"direction_fonts": current, "suggestion": suggestion}))
        print("# 输出方向换字体设置" + (" · 有简体字体建议" if suggestion else ""))
        return 0

    proposed = dict(current)
    if args.clear:
        proposed.pop(args.direction, None)
    else:
        old_direction = _status_object(current.get(args.direction, {}), args.direction)
        old_map = _status_object(old_direction.get("map", {}), "map")
        mappings = {font_name(source).casefold(): (source, target) for source, target in old_map.items()}
        updated = set()
        for item in args.map:
            source, sep, target = item.partition("=")
            if not sep:
                raise ValueError("--map 格式为 FROM=TO")
            source, target = font_name(source), font_name(target)
            key = source.casefold()
            if key in updated:
                raise ValueError(f"重复登记字体：{source}")
            updated.add(key)
            mappings[key] = source, target
        fallback = old_direction.get("fallback", [])
        if args.fallback is not None:
            fallback = [font_name(name) for name in args.fallback.split(",")] if args.fallback else []
        proposed[args.direction] = {**old_direction, "map": dict(mappings.values()), "fallback": fallback}

    backup = None
    if args.write and proposed != current:
        if proposed:
            template["direction_fonts"] = proposed
        else:
            template.pop("direction_fonts", None)
        backup = _save_direction_fonts(_QueryProject(path.parent, data), path, original, proposed, locks)
    status = "written" if backup else "unchanged" if args.write else "dry_run"
    print(_json({"direction": args.direction, "current": current, "proposed": proposed,
                 "status": status, "backup": str(backup) if backup is not None else None}))
    labels = {"written": "已备份并写入", "unchanged": "设置相同，未写入", "dry_run": "试跑，未写入"}
    print(f"# 输出方向换字体 · {args.direction} · {labels[status]}")
    return 0


def _positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("需要大于 0 的整数")
    return number


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description="查询、修改和还原双语字幕工坊工程")
    commands = parser.add_subparsers(dest="command", required=True)
    version = commands.add_parser("version", help="查看版本和源码指纹")
    version.add_argument("--human", action="store_true", help="使用人读格式")
    query = commands.add_parser("query", help="查字幕组")
    query.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    query.add_argument("--episode", metavar="E", help="集号，例如 S01E04、E04 或 4")
    query.add_argument("--group", metavar="GID", help="组 ID")
    query.add_argument("--member", metavar="MID", help="成员 ID")
    query.add_argument("--row", type=_positive_int, metavar="N", help="列表行号，从 1 开始")
    query.add_argument("--time", metavar="T", help="毫秒数或时间，例如 1:31.82")
    query.add_argument("--text", dest="search", metavar="STR", help="在编辑文字和来源原文里查子串")
    query.add_argument("--human", action="store_true", help="使用人读格式")
    query.add_argument("--no-export", action="store_true", help="省略导出的 ASS 行")
    query.add_argument("--direction", choices=("traditional", "simplified"), help="覆盖工程的中文导出方向")
    query.add_argument("--limit", type=_positive_int, default=20, help="文字查询最多返回的组数")
    history = commands.add_parser("history", help="列出一行的文字版本和建议，或写入历史记录",
                                  epilog="回填请用 history backfill --help，导入建议请用 history import-suggestions --help。")
    history.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    history.add_argument("--episode", required=True, metavar="E", help="集号")
    history.add_argument("--row", required=True, type=_positive_int, metavar="N", help="列表行号，从 1 开始")
    history.add_argument("--member", metavar="MID", help="只列出指定成员")
    history.add_argument("--json", action="store_true", help="输出原始历史记录")
    status = commands.add_parser("status", help="按成品清单检查工程和 ASS")
    status.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    status.add_argument("--manifest", required=True, type=Path, help="成品清单 JSON 文件")
    status.add_argument("--human", action="store_true", help="使用人读格式")
    export = commands.add_parser("export", help="导出整季发布用 ASS 和成品清单")
    export.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    export.add_argument("--season", action="store_true", help="按整季发布规则导出（默认）")
    export.add_argument("--out", required=True, type=Path, help="工程目录以外的输出文件夹")
    export.add_argument("--episode", action="append", metavar="E", help="集号，可重复指定，默认整季")
    export.add_argument("--no-embed-fonts", action="store_true", help="不内嵌字体")
    export.add_argument("--overwrite-modified", action="store_true", help="允许覆盖清单外或有改动的成品")
    apply = commands.add_parser("apply", help="核对或写入变更单")
    apply.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    apply.add_argument("changeset", type=Path, help="变更单 JSON 文件")
    apply.add_argument("--write", action="store_true", help="关闭目标工程后，核对、备份并写入")
    apply.add_argument("--human", action="store_true", help="使用人读格式")
    backups = commands.add_parser("backups", help="列出一集的备份")
    restore = commands.add_parser("restore", help="查看差异或从备份还原一集")
    for command in (backups, restore):
        command.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
        command.add_argument("--episode", required=True, help="集号")
        command.add_argument("--human", action="store_true", help="使用人读格式")
    restore.add_argument("--backup", required=True, help="备份的文件名，见 backups 命令")
    restore.add_argument("--write", action="store_true", help="关闭目标工程后，备份当前文档并还原")
    render = commands.add_parser("check", help="只读检查字幕渲染")
    render.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    render.add_argument("--episode", action="append", metavar="E", help="集号，可重复指定，默认整季")
    render.add_argument("--direction", choices=("both", *DIRECTIONS), default="both", help="中文导出方向")
    render.add_argument("--only", type=_check_kinds, metavar="kind,...", help="只检查指定类别，以逗号分隔")
    render.add_argument("--cps-zh", type=_positive_float, default=RenderCheckSettings.cps_zh, help="译文读速上限（字/秒）")
    render.add_argument("--min-duration", type=_positive_int, default=RenderCheckSettings.min_duration_ms,
                        help="对白最短显示时间（毫秒）")
    render.add_argument("--human", action="store_true", help="使用人读格式")
    suggest_cmd = commands.add_parser("suggest", help="用规则检查已保存的字幕并列出建议")
    suggest_cmd.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    suggest_cmd.add_argument("--episode", action="append", metavar="E", help="集号，可重复指定，默认整季")
    suggest_cmd.add_argument("--rules", type=lambda value: tuple(rule.strip() for rule in value.split(",")),
                             default=SUGGEST_RULES, metavar=",".join(SUGGEST_RULES),
                             help="以逗号分隔，默认执行全部规则")
    suggest_cmd.add_argument("--out", type=Path, metavar="FILE", help="将建议写成变更单 JSON")
    suggest_cmd.add_argument("--label", metavar="TEXT", help="变更单标签")
    signs_cmd = commands.add_parser("signs", help="检测片中文字，建议画面字起止时间")
    signs_cmd.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    signs_cmd.add_argument("--episode", required=True, metavar="E", help="集号")
    signs_cmd.add_argument("--group", action="append", metavar="G", help="画面字组 ID，可重复指定")
    signs_cmd.add_argument("--all", action="store_true", help="查全部可见画面字组，跳过手调和采用建议的时间端")
    signs_cmd.add_argument("--region", type=_signs_region, default="band", metavar="band|full|x0,y0,x1,y1",
                           help="检测区域，默认学习本集的底部硬字幕横条")
    signs_cmd.add_argument("--fade", choices=("visible", "full"), default="visible", help="淡变按刚能看见或完全显示对齐")
    signs_cmd.add_argument("--images", type=Path, metavar="DIR", help="保存低可信度时间边的前后对照小图")
    signs_cmd.add_argument("--out", type=Path, metavar="FILE", help="将建议写成变更单 JSON")
    terms_cmd = commands.add_parser("terms", help="只读检查已保存字幕的术语一致性")
    terms_cmd.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    terms_cmd.add_argument("--episode", action="append", metavar="E", help="集号，可重复指定，默认整季")
    terms_cmd.add_argument("--human", action="store_true", help="使用人读格式")
    fonts = commands.add_parser("fonts", help="查看或修改输出方向换字体设置")
    fonts.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    fonts.add_argument("--direction", choices=DIRECTIONS, help="要修改的中文导出方向")
    fonts.add_argument("--map", action="append", default=[], metavar="FROM=TO", help="登记字体映射，可重复指定")
    fonts.add_argument("--fallback", metavar="A,B", help="替换该方向的候选字体列表，以逗号分隔")
    fonts.add_argument("--clear", action="store_true", help="清除该方向的字体设置")
    fonts.add_argument("--write", action="store_true", help="关闭目标工程后备份并写入")
    backfill = argparse.ArgumentParser(prog=f"{history.prog} backfill", description="从备份和变更单回填修改历史")
    backfill.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    backfill.add_argument("--episode", metavar="E", help="集号，省略时试跑或回填所有集")
    backfill.add_argument("--changesets", nargs="+", action="extend", type=Path, default=[], metavar="DIR",
                          help="递归查找变更单的目录，可指定多个")
    backfill.add_argument("--attribution", action="append", type=Path, default=[], metavar="FILE",
                          help="归属清单，可重复指定")
    backfill.add_argument("--write", action="store_true", help="关闭目标工程后写入，默认只试跑")
    backfill.add_argument("--json", action="store_true", help="输出 JSON 报告")
    backfill.set_defaults(command="history-backfill")
    imports = argparse.ArgumentParser(prog=f"{history.prog} import-suggestions", description="导入文字建议")
    imports.add_argument("project", type=Path, help="包含 subkit-project.json 的 .DuoSub 工程目录")
    imports.add_argument("file", type=Path, help="建议 JSON 文件")
    imports.add_argument("--write", action="store_true", help="关闭目标工程后写入，默认只试跑")
    imports.add_argument("--json", action="store_true", help="输出 JSON 报告")
    imports.set_defaults(command="history-import-suggestions")
    history_parsers = {"backfill": backfill, "import-suggestions": imports}
    if argv[:1] == ["history"] and len(argv) > 1 and argv[1] in history_parsers:
        args = history_parsers[argv[1]].parse_args(argv[2:])
    elif argv[:2] == ["history", "--json"] and len(argv) > 2 and argv[2] in history_parsers:
        args = history_parsers[argv[2]].parse_args(["--json", *argv[3:]])
    else:
        args = parser.parse_args(argv)

    if args.command == "version":
        info = version_info()
        if args.human:
            dirty = {True: "有", False: "无", None: "未知"}[info["dirty"]]
            print(f"DuoSub {info['app']} · 提交 {info['commit'] or '未知'} · "
                  f"未提交改动 {dirty} · 源码指纹 {info['source_sha']}")
        else:
            print(_json(info))
        return 0

    write_commands = {"apply": (apply, _apply), "restore": (restore, _restore), "fonts": (fonts, _fonts),
                      "history-backfill": (backfill, _history_backfill),
                      "history-import-suggestions": (imports, _history_import_suggestions)}
    if args.command in write_commands:
        command, handler = write_commands[args.command]
        locks = set()
        try:
            return handler(args, locks)
        except (OSError, ValueError, KeyError) as exc:
            command.error(str(exc))
        finally:
            for lock in locks:
                lock.release()

    if args.command == "suggest":
        try:
            return _suggest(args)
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            suggest_cmd.error(str(exc))

    if args.command == "signs":
        if not (args.group or args.all):
            signs_cmd.error("请用 --group 指定画面字组，或用 --all 检查这一集")
        if args.group and args.all:
            signs_cmd.error("--group 和 --all 请选择一种")
        try:
            return _signs(args)
        except (OSError, ValueError, KeyError, RuntimeError, TimeoutExpired) as exc:
            signs_cmd.error(str(exc))

    if args.command == "terms":
        try:
            return _terms(args)
        except (OSError, ValueError, KeyError) as exc:
            terms_cmd.error(str(exc))

    if args.command == "export":
        return _export(args)

    if args.command == "status":
        try:
            return _status(args)
        except (OSError, ValueError, KeyError) as exc:
            status.error(str(exc))

    if args.command == "history":
        try:
            return _history(args)
        except (OSError, ValueError, KeyError) as exc:
            history.error(str(exc))

    if args.command == "backups":
        try:
            return _backups(args)
        except (OSError, ValueError, KeyError) as exc:
            backups.error(str(exc))

    if args.command == "check":
        try:
            return _check(args)
        except (OSError, ValueError, KeyError, RenderCheckError) as exc:
            render.error(str(exc))

    human = args.human
    locators = [args.group, args.member, args.time, args.search]
    if args.group is None:
        locators.append(args.row)
    if sum(value is not None for value in locators) != 1:
        query.error("请用 --group、--member、--row、--time 或 --text STR 指定一种查询")
    if args.search == "":
        query.error("查找文字不能为空")
    if args.episode is None and (args.row is not None or args.time is not None):
        query.error("--row 和 --time 需要 --episode")
    try:
        if args.time is not None:
            args.time = parse_time(args.time)
        records = _query(args)
    except (OSError, ValueError) as exc:
        query.error(str(exc))

    info = version_info()
    for record in records:
        if human:
            _print_group(record)
        else:
            print(_json(record))
    count = len(records)
    location = f"{records[0]['episode']} row {records[0]['row']} · " if count == 1 else ""
    summary = "1 group" if count == 1 else f"{count} groups"
    print(f"# {summary} · {location}DuoSub {info['app']} (source_sha {info['source_sha']})")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
