"""DuoSub changeset format, expectation checks and transactional edits (no Qt)."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
import json
from pathlib import Path
import re
from typing import Any, Iterable

from ..model.document import GROUP_KINDS, MEMBER_ROLES, Document, Group, Member
from .convert import DIALOGUE_ROLES
from .editor_text import editing_text
from .merge import MergeSettings
from .ops import Editor
from .render_origin import EFFECT_OWN, SOURCE_TAGS_OFF, source_effect, source_id
from .text_history import WRITERS, TextHistory, manual_overwrite_warning, text_stamp
from .time_input import parse_time

_GROUP_FIELDS = ("kind", "position", "start", "end", "time_target", "hidden")
_MEMBER_FIELDS = ("text", "style", "role", "overrides", "source_tags_off", "effect")
_EXPECT_ONLY = ("start_src", "end_src", "state", "text_src")
_TIME_FIELDS = ("start", "end")
_TIME_SOURCES = ("manual", "adopted", "tool", "autotime")
_TARGETS = ("group", "original", "translation")
_TIME_TEXT = re.compile(r"(?:(?:[0-9]+:)?[0-9]{1,2}:)?[0-9]{1,2}\.[0-9]{2}")


PASSING_STATUSES = ("ok", "warning")


class ChangesetError(ValueError):
    def __init__(self, change_id: str | int, field: str, message: str) -> None:
        self.change_id = change_id
        self.field = field
        self.detail = message
        super().__init__(f"变更 {change_id} 的 {field}：{message}")


@dataclass(frozen=True)
class Change:
    id: str | int
    episode: str
    group: str
    row: int | None
    member: str | None
    expect: dict[str, Any]
    values: dict[str, Any]
    reason: str | None
    confidence: str | None = None
    requires: tuple[str | int, ...] = ()
    images: dict[str, dict[str, str]] | None = None

    def error(self, field: str, message: str) -> ChangesetError:
        return ChangesetError(self.id, field, message)


@dataclass(frozen=True)
class Changeset:
    label: str
    changes: tuple[Change, ...]
    author: str | None = None
    batch: str | None = None


class _JSONObject(dict):
    def __init__(self, pairs):
        super().__init__()
        self.duplicates = []
        for key, value in pairs:
            if key in self:
                self.duplicates.append(key)
            self[key] = value


def _object(value, change_id, path, fields=None):
    if not isinstance(value, dict):
        raise ChangesetError(change_id, path, "应为 JSON 对象")
    prefix = f"{path}." if path else ""
    if isinstance(value, _JSONObject) and value.duplicates:
        raise ChangesetError(change_id, prefix + value.duplicates[0], "字段重复")
    if fields is not None:
        for name in value:
            if name not in fields:
                raise ChangesetError(change_id, prefix + name, "未知字段")
    return value


def _required_string(value, change_id, field):
    if not isinstance(value, str) or not value.strip():
        raise ChangesetError(change_id, field, "应为非空字符串")
    return value


def _time(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and _TIME_TEXT.fullmatch(value):
        return parse_time(value if ":" in value else "0:" + value)
    raise ValueError("应为非负毫秒整数或时间文字（如 0:01:23.45）")


def _check_nested(value, change_id, path):
    if isinstance(value, dict):
        for key, child in _object(value, change_id, path).items():
            _check_nested(child, change_id, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _check_nested(child, change_id, f"{path}[{index}]")
    elif isinstance(value, float) and not (-float("inf") < value < float("inf")):
        raise ChangesetError(change_id, path, "应为有限数值")


def _validate_field(change, name, value, *, writing):
    path = ("set." if writing else "expect.") + name
    if name in _TIME_FIELDS:
        try:
            _time(value)
        except ValueError as exc:
            raise change.error(path, str(exc)) from exc
        return
    choices = {
        "position": ("top", "bottom", "alt"), "role": MEMBER_ROLES,
        "kind": ("dialogue", "sign") if writing else GROUP_KINDS, "state": ("auto", "confirmed"),
        "time_target": _TARGETS, "start_src": (*_TIME_SOURCES, None), "end_src": (*_TIME_SOURCES, None),
        "text_src": (*WRITERS, None),
    }
    if name in choices:
        if value not in choices[name]:
            raise change.error(path, "无效值，应为 " + "／".join("null" if v is None else v for v in choices[name]))
    elif name in ("hidden", "source_tags_off"):
        if type(value) is not bool:
            raise change.error(path, "应为 true 或 false")
    elif name == "overrides":
        _object(value, change.id, path)
        _check_nested(value, change.id, path)
        if writing and any(v is None for v in value.values()):
            raise change.error(path, "覆盖项为完整字典，删除项请直接省略")
    elif name == "style" and writing:
        _required_string(value, change.id, path)
    elif not (isinstance(value, str) or (name == "effect" and value is None)):
        raise change.error(path, "应为字符串或 null" if name == "effect" else "应为字符串")


def _is_change_id(value):
    return type(value) is int or (isinstance(value, str) and bool(value.strip()))


def _parse_change(value, index):
    raw_id = value.get("id", index) if isinstance(value, dict) else index
    change_id = raw_id if _is_change_id(raw_id) else index
    obj = _object(value, change_id, f"changes[{index}]",
                  ("id", "episode", "group", "row", "member", "expect", "set", "reason", "confidence", "requires", "images"))
    if not _is_change_id(raw_id):
        raise ChangesetError(change_id, "id", "应为非空字符串或整数")
    requires = obj.get("requires", [])
    if not isinstance(requires, list) or not all(_is_change_id(value) for value in requires):
        raise ChangesetError(change_id, "requires", "应为变更 ID 列表，ID 为非空字符串或整数")
    episode = obj.get("episode")
    if type(episode) is int and episode > 0:
        episode = str(episode)
    episode = _required_string(episode, change_id, "episode")
    group = _required_string(obj.get("group"), change_id, "group")
    row = obj.get("row")
    if "row" in obj and (type(row) is not int or row < 1):
        raise ChangesetError(change_id, "row", "应为从 1 开始的行号")
    member = _required_string(obj["member"], change_id, "member") if "member" in obj else None
    reason = obj.get("reason")
    if "reason" in obj and not isinstance(reason, str):
        raise ChangesetError(change_id, "reason", "应为字符串")
    confidence = obj.get("confidence")
    if "confidence" in obj and (not isinstance(confidence, str) or confidence not in ("high", "medium", "low")):
        raise ChangesetError(change_id, "confidence", "应为 high／medium／low")
    expect = _object(obj.get("expect"), change_id, "expect", (*_GROUP_FIELDS, *_MEMBER_FIELDS, *_EXPECT_ONLY))
    values = _object(obj.get("set"), change_id, "set", (*_GROUP_FIELDS, *_MEMBER_FIELDS, *_EXPECT_ONLY))
    if not values:
        raise ChangesetError(change_id, "set", "应包含至少一个写入字段")
    images = None
    if "images" in obj:
        images = _object(obj["images"], change_id, "images", _TIME_FIELDS)
        for edge, pair in images.items():
            if edge not in values:
                raise ChangesetError(change_id, f"images.{edge}", "需要对应的时间改动")
            pair = _object(pair, change_id, f"images.{edge}", ("before", "after"))
            for phase in ("before", "after"):
                _required_string(pair.get(phase), change_id, f"images.{edge}.{phase}")
    change = Change(change_id, episode, group, row, member, expect, values, reason, confidence, tuple(requires), images)
    for writing, fields in ((False, expect), (True, values)):
        for name, field_value in fields.items():
            path = ("set." if writing else "expect.") + name
            if (name in _MEMBER_FIELDS or name == "text_src") != (member is not None):
                raise change.error(path, "成员级字段需要 member" if member is None else "组级字段不能带 member")
            if writing and name in _EXPECT_ONLY:
                raise change.error(path, "只能用于核对")
            if not writing and name == "time_target":
                raise change.error(path, "只能用于写入时间")
            if writing and name != "time_target" and name not in expect:
                raise change.error(path, "expect 缺少同名字段")
            _validate_field(change, name, field_value, writing=writing)
    if "time_target" in values and not values.keys() & set(_TIME_FIELDS):
        raise change.error("set.time_target", "需要同时写入 start 或 end")
    return change


def load_changeset(path: Path) -> Changeset:
    return parse_changeset(path.read_text(encoding="utf-8"))


def parse_changeset(text: str) -> Changeset:
    """Parse JSON, preserving duplicate keys until their field and change are known."""
    data = json.loads(text, object_pairs_hook=_JSONObject)
    root = _object(data, "单", "", ("format", "format_version", "label", "changes", "author", "batch"))
    if root.get("format") != "duosub-changeset":
        raise ChangesetError("单", "format", "应为 duosub-changeset")
    if type(root.get("format_version")) is not int or root["format_version"] != 1:
        raise ChangesetError("单", "format_version", "应为 1")
    label = _required_string(root.get("label"), "单", "label")
    author = _required_string(root["author"], "单", "author") if "author" in root else None
    batch = _required_string(root.get("batch", label), "单", "batch")
    entries = root.get("changes")
    if not isinstance(entries, list) or not entries:
        raise ChangesetError("单", "changes", "应为非空列表")
    changes = tuple(_parse_change(item, index) for index, item in enumerate(entries, 1))
    _dependency_waves(changes)
    return Changeset(label, changes, author=author, batch=batch)


def _dependency_waves(changes):
    if not any(change.requires for change in changes):
        return (changes,)
    indices = defaultdict(list)
    for index, change in enumerate(changes):
        indices[change.id].append(index)
    graph = TopologicalSorter()
    for index, change in enumerate(changes):
        predecessors = []
        for requirement in change.requires:
            if requirement == change.id:
                raise change.error("requires", "不能依赖本条变更")
            matches = indices.get(requirement, ())
            if not matches:
                raise change.error("requires", f"找不到变更 {requirement!r}")
            if len(matches) != 1:
                raise change.error("requires", f"依赖的变更 ID {requirement!r} 重复")
            predecessors.append(matches[0])
        graph.add(index, *predecessors)
    try:
        graph.prepare()
    except CycleError as exc:
        raise changes[exc.args[1][0]].error("requires", "变更依赖成环") from exc
    waves = []
    while graph.is_active():
        ready = graph.get_ready()
        waves.append(tuple(changes[index] for index in sorted(ready)))
        graph.done(*ready)
    return waves


def validate_dependency_episodes(changeset: Changeset, resolved: dict[str, str | None]) -> None:
    """Validate same-episode dependencies after the caller resolves selectors and aliases."""
    by_id = {change.id: change for change in changeset.changes}
    for change in changeset.changes:
        for requirement in change.requires:
            episode = resolved[change.episode]
            required_episode = resolved[by_id[requirement].episode]
            if episode is None or required_episode is None:
                raise change.error("requires", f"无法解析本条或所依赖变更 {requirement!r} 的集号")
            if episode != required_episode:
                raise change.error("requires", f"依赖的变更 {requirement!r} 必须属于同一集")


def changeset_backup_label(label: str) -> str:
    return "变更单前-" + re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", label)[:40].rstrip(" .")


def member_time_sources(member: Member) -> dict[str, str | None]:
    sources = member.extra.get("time_src") or {}
    if "time_src" not in member.extra and member.extra.get("time_manual"):
        return dict.fromkeys(_TIME_FIELDS, "manual")
    return {edge: sources.get(edge) if sources.get(edge) in _TIME_SOURCES else None for edge in _TIME_FIELDS}


@dataclass
class StyleCatalog:
    template: set[str]
    sources: dict[str, set[str]]

    def contains(self, member: Member, name: str) -> bool:
        return name in self.template or (
            bool(member.extra.get("source_style")) and name in self.sources.get(source_id(member), ())
        )


def episode_styles(episode) -> StyleCatalog:
    """Use the actual project template and source style definitions, before export prunes unused styles."""
    from .export import _source_doc_for

    template = {s.name for s in episode.project.template().styles if not s.name.startswith("@")}
    sources = {}
    for sid, source in episode.sources.items():
        ass = _source_doc_for(source, episode.dir)
        if ass is not None:
            sources[sid] = {s.name for s in ass.styles}
    return StyleCatalog(template, sources)


def group_time_source(doc: Document, group: Group, edge: str) -> str | None:
    time = doc.group_time(group)[_TIME_FIELDS.index(edge)]
    sources = {member_time_sources(m)[edge] for m in doc.members_of(group) if getattr(m, edge) == time}
    return next((source for source in _TIME_SOURCES if source in sources), None)


def _current(doc: Document, group: Group, member: Member | None, field: str):
    if field in _TIME_FIELDS:
        return doc.group_time(group)[_TIME_FIELDS.index(field)]
    if field in ("start_src", "end_src"):
        return group_time_source(doc, group, field.removesuffix("_src"))
    if field == "position":
        roles = {m.role for m in doc.members_of(group) if m.role in DIALOGUE_ROLES}
        return "top" if roles == {"top"} else "alt" if "alt" in roles else "bottom"
    if field == "hidden":
        return "hidden" in group.flags
    if field in ("kind", "state"):
        return getattr(group, field)
    if field == "text":
        return editing_text(member)
    if field == "text_src":
        return text_stamp(member).get("by")
    if field == "source_tags_off":
        return bool(member.extra.get(SOURCE_TAGS_OFF))
    return deepcopy(getattr(member, field))


def _report(change: Change, *, episode=None, row=None, error=None):
    for field in dict.fromkeys((*change.expect, *change.values)):
        record = {
            "id": change.id, "episode": episode or change.episode, "row": change.row if row is None else row,
            "group": change.group, "member": change.member, "field": field,
            "expected": change.expect.get(field), "current": None, "new": change.values.get(field),
            "status": "error" if error else "ok", "message": error or "",
        }
        if change.reason is not None:
            record["reason"] = change.reason
        yield record


def unavailable_change(change: Change, message: str, *, episode=None) -> list[dict]:
    return list(_report(change, episode=episode, error=message))


def check_change(doc: Document, change: Change, *, episode=None, styles: StyleCatalog | None = None,
                 history: TextHistory | None = None) -> list[dict]:
    """Check a change against the exact editor state, returning a row per field."""
    try:
        row = doc.group_index(change.group) + 1
    except KeyError:
        return unavailable_change(change, "找不到组", episode=episode)
    group = doc.groups[row - 1]
    member = doc.members.get(change.member)
    error = None
    if change.row is not None and change.row != row:
        error = f"行号和组 ID 对不上（期望 {change.row}，当前 {row}）"
    elif change.member is not None:
        if member is None:
            error = "找不到成员"
        elif member.group != group.id or member.id not in group.members:
            error = "成员不属于该组"

    rows = list(_report(change, episode=episode, row=row, error=error))
    if error:
        return rows
    for record in rows:
        field = record["field"]
        if field == "time_target":
            continue
        current = record["current"] = _current(doc, group, member, field)
        expected = record["expected"]
        if field in _TIME_FIELDS:
            # Same half-up centisecond rounding as the CLI query's time text.
            matches = (current + 5) // 10 == (_time(expected) + 5) // 10
        else:
            matches = current == expected
        if not matches:
            record.update(status="mismatch", message="与期望现状不符")
        elif field == "style" and field in change.values and (
                styles is None or not styles.contains(member, change.values[field])):
            record.update(status="error", message=f"该集导出样式中找不到 {change.values[field]!r}")
        elif field == "text" and field in change.values and current != change.values[field]:
            stamp = text_stamp(member)
            if stamp.get("by") == "manual":
                record.update(status="warning", message=manual_overwrite_warning(stamp, history))
    return rows


def check_changes(doc: Document, changes: Iterable[Change], *, episode=None, styles: StyleCatalog | None = None,
                  history: TextHistory | None = None) -> list[dict]:
    """Check all changes for one resolved episode, including duplicates across episode aliases."""
    return [row for _, rows in _check_wave(doc, changes, episode=episode, styles=styles, history=history, seen=set())
            for row in rows]


def _check_wave(doc, changes, *, episode, styles, history, seen):
    for change in changes:
        rows = check_change(doc, change, episode=episode, styles=styles, history=history)
        for record in rows:
            # Member fields are per member: CN and JP text of one group may both change.
            key = (record["group"], record["member"], record["field"])
            if key in seen:
                record.update(status="error", message="同一组的字段重复" if record["member"] is None
                              else "同一成员的字段重复")
            seen.add(key)
        yield change, rows


def _set_times(editor, group, fields):
    by_target = defaultdict(dict)
    for edge in _TIME_FIELDS:
        if edge in fields:
            change = fields[edge]
            by_target[change.values.get("time_target", "group")][edge] = _time(change.values[edge])
    written = {}
    for target, times in by_target.items():
        members = [m for m in editor.doc.members_of(group) if m.role != "comment"
                   and (target == "group" or m.lane == target)]
        first = next(iter(times))
        if not members:
            raise fields[first].error(first, f"没有可调整时间的成员（{target}）")
        before = {m.id: (m.start, m.end) for m in members}
        editor.set_group_time(group.id, target=target, source="tool", **times)
        for member in members:
            for edge, old in zip(_TIME_FIELDS, before[member.id]):
                actual = getattr(member, edge)
                if edge not in times and actual != old:
                    raise fields[first].error(first, f"会同时移动未指定的 {edge}")
                if edge in times and (actual != times[edge] or (
                        old != actual and member_time_sources(member)[edge] != "tool")):
                    raise fields[edge].error(edge, "时间或工具调整来源复核不符")
        written.update(times)
    return written


def apply_changes(editor: Editor, changes: Iterable[Change], *, label: str, styles: StyleCatalog | None = None,
                  role_styles: dict[str, str] | None = None,
                  approved_by: str | None = None, changeset: Changeset | None = None,
                  changeset_sha: str | None = None) -> dict[tuple[str, str | None, str], Any]:
    """Check, apply and verify one resolved episode as one undo step.

    Returns the resulting values, keyed by (group ID, member ID or None, field). The caller owns saving.
    """
    return _apply_changes(editor, tuple(changes), label=label, styles=styles, role_styles=role_styles,
                          approved_by=approved_by, changeset=changeset, changeset_sha=changeset_sha)


def apply_changes_with_report(scratch: Editor, changes: Iterable[Change], *, label: str, episode: str,
                              styles: StyleCatalog | None = None, role_styles: dict[str, str] | None = None,
                              history: TextHistory | None = None, approved_by: str | None = None,
                              changeset: Changeset | None = None, changeset_sha: str | None = None
                              ) -> tuple[list[dict], dict[tuple[str, str | None, str], Any]]:
    """Apply on a scratch editor, retaining per-field checks in input order even on failure."""
    changes = tuple(changes)
    checked = {}
    try:
        written = _apply_changes(scratch, changes, label=label, styles=styles, role_styles=role_styles,
                                 episode=episode, checked=checked, history=history, approved_by=approved_by,
                                 changeset=changeset, changeset_sha=changeset_sha)
    except ChangesetError as exc:
        written = {}
        for rows in reversed(checked.values()):
            record = next((row for row in rows if row["id"] == exc.change_id and row["field"] == exc.field), None)
            if record is not None:
                if record["status"] in PASSING_STATUSES:
                    record.update(status="error", message=exc.detail)
                break
        else:
            raise
    records = []
    for change in changes:
        rows = checked.get(id(change))
        if rows is None:
            rows = unavailable_change(change, "前一轮未通过，无法核对本条", episode=episode)
        records.extend(rows)
    return records, written


def _apply_changes(editor, changes, *, label, styles, role_styles, episode=None, checked=None, history=None,
                   approved_by=None, changeset=None, changeset_sha=None):
    if not changes:
        return {}
    waves = _dependency_waves(changes)
    role_styles = {**MergeSettings().styles, **(role_styles or {})}
    seen = set()
    if history is None:
        history = editor.history.recorder

    def check(wave):
        first_error = None
        for change, rows in _check_wave(editor.doc, wave, episode=episode, styles=styles, history=history, seen=seen):
            if checked is not None:
                checked[id(change)] = rows
            if first_error is None:
                first_error = next((row for row in rows if row["status"] not in PASSING_STATUSES), None)
        if first_error is not None:
            raise ChangesetError(first_error["id"], first_error["field"], first_error["message"])

    check(waves[0])

    def apply(tx):
        written = {}
        text_changed = False
        for index, wave in enumerate(waves):
            if index:
                check(wave)
            values, edited_text = _write_wave(editor, wave, styles, role_styles)
            written.update(values)
            text_changed |= edited_text
        # Nested setters also set this hint. The entire step must report text edits.
        tx.keeps_text = not text_changed
        return written

    batch = (changeset.batch or changeset.label) if changeset is not None else None
    member_changes = {change.member: change for change in changes if change.member is not None}
    # A separate style/role row must not replace the attribution of the text edit.
    member_changes.update((change.member, change) for change in changes if "text" in change.values)
    with editor.writing(
        by="tool", tool="改动集", author=changeset.author if changeset is not None else None,
        batch=batch, batch_label=batch, changeset_sha=changeset_sha, approved_by=approved_by,
        reasons={mid: change.reason for mid, change in member_changes.items()},
        confidences={mid: change.confidence for mid, change in member_changes.items()},
        changes={mid: str(change.id) for mid, change in member_changes.items()},
    ):
        return editor.history.run(label, apply)


def _write_wave(editor, changes, styles, role_styles):
    doc = editor.doc
    # (member ID or None for group fields, field) -> change, per group.
    by_group = defaultdict(dict)
    for change in changes:
        by_group[change.group].update({(change.member, field): change for field in change.values})

    def member_changes(fields, name):
        return [(mid, change) for (mid, field), change in fields.items() if mid is not None and field == name]

    written = {}
    text_changed = False
    for kind, convert in (("dialogue", editor.convert_to_dialogue), ("sign", editor.convert_to_sign)):
        targets = [gid for gid, fields in by_group.items() if (None, "kind") in fields
                   and fields[None, "kind"].values["kind"] == kind and doc.group(gid).kind != kind]
        if targets:
            plan = convert(targets, styles=role_styles)
            extra = set(plan.gids).difference(targets)
            if extra:
                raise by_group[targets[0]][None, "kind"].error(
                    "kind", "转换会同时改动未指定的组：" + "、".join(sorted(extra)))
    for gid, fields in by_group.items():
        group = doc.group(gid)
        group_fields = {field: change for (mid, field), change in fields.items() if mid is None}
        for mid, change in member_changes(fields, "text"):
            text_changed |= editing_text(doc.members[mid]) != change.values["text"]
            editor.replace_editor_text(mid, change.values["text"])
        member_styles = {}
        for field, index in (("role", 0), ("style", 1)):
            for mid, change in member_changes(fields, field):
                member_styles.setdefault(mid, [None, None])[index] = change.values[field]
        if member_styles:
            drop_source_style = set()
            if styles is not None:
                for mid, (_, name) in member_styles.items():
                    member = doc.members[mid]
                    if ("source_style" in member.extra and name in styles.template
                            and name not in styles.sources.get(source_id(member), ())):
                        drop_source_style.add(mid)
            editor.set_member_styles({mid: tuple(values) for mid, values in member_styles.items()},
                                     drop_source_style=drop_source_style)
        if "position" in group_fields:
            change = group_fields["position"]
            result = editor.set_vertical([gid], change.values["position"], styles=role_styles)
            if result.skipped:
                raise change.error("position", result.skipped[0].reason)
        overrides = {}
        for mid, change in member_changes(fields, "overrides"):
            wanted = change.values["overrides"]
            current = doc.members[mid].overrides
            overrides[mid] = {**dict.fromkeys(current.keys() - wanted.keys()), **deepcopy(wanted)}
        if overrides:
            editor.set_overrides(overrides)
        for value in (True, False):
            mids = [mid for mid, change in member_changes(fields, "source_tags_off")
                    if change.values["source_tags_off"] is value]
            if mids:
                editor.set_source_tags_off(mids, value)
        effects = {mid: change.values["effect"] for mid, change in member_changes(fields, "effect")}
        if effects:
            editor.set_effects(effects)
        written.update({(gid, None, key): value for key, value in _set_times(editor, group, group_fields).items()})
        if "hidden" in group_fields:
            editor.hide_many([gid], group_fields["hidden"].values["hidden"])
    for gid, fields in by_group.items():
        group = doc.group(gid)
        for (mid, field), change in fields.items():
            if field in (*_TIME_FIELDS, "time_target"):
                continue
            member = doc.members.get(mid)
            wanted = change.values[field]
            current = _current(doc, group, member, field)
            if field == "effect":
                own = bool(member.extra.get(EFFECT_OWN))
                if wanted is None:
                    wanted = source_effect(member, editor.sources)
                    if wanted is None or own:
                        raise change.error(field, "无法恢复原字幕的特效栏")
                elif not own:
                    raise change.error(field, "写入后的特效栏仍沿用原字幕")
            if current != wanted:
                raise change.error(field, f"写入复核不符，期望 {wanted!r}，实际 {current!r}")
            written[gid, mid, field] = current
    return written, text_changed
