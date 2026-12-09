"""Build, verify and publish a season delivery from saved project inputs."""

from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from ..ass.document import AssDocument
from ..languages import get_language
from ..local_paths import local_value
from ..model.serialize import read_json
from ..templates import scheme_from_dict
from . import batch, season_export
from .display import DisplayRules, display_name
from .instance import FileLock, FileLockBusy, read_lock_info
from .readonly import ReadOnlyEpisode, ReadOnlyProject
from .reference_report import preflight_targets
from .workspace import DOCUMENT_FILE, EPISODE_FILE, PROJECT_FILE


MANIFEST_NAME = "成品清单.json"
_SECTIONS = ("[script info]", "[v4+ styles]", "[events]")
_DIRECTIONS = {"zh-Hans": "simplified", "zh-Hant": "traditional"}


def file_sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _optional_sha(path: Path) -> str | None:
    try:
        return file_sha(path)
    except FileNotFoundError:
        return None


def manifest_hash(value, label) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError(f"{label} 的清单 SHA-256 无效")
    return value.lower()


@dataclass
class DeliveryFile:
    episode: str
    direction: str | None
    path: str
    status: str = "error"
    sha256: str | None = None
    bytes: int | None = None
    events: int | None = None
    misplaced_events: int | None = None
    sync: str | dict | None = None
    message: str = ""


@dataclass
class _Target:
    file: DeliveryFile
    path: Path
    override_direction: str | None
    original_sha: str | None = None


def _season_plan(project, entries, out):
    release = project.settings()["release"]
    lang = project.languages.get("translation", "zh-Hant")
    is_chinese = any(get_language(code).code in _DIRECTIONS for code in project.languages.values())
    both = release.get("zh_both", is_chinese)
    if both:
        return season_export.plan(entries, out, release.get("season_simplified_suffix", "zh-Hans"),
                                  traditional_suffix=release.get("season_traditional_suffix", "zh-Hant"),
                                  check_files=False)
    suffix, error = season_export.check_suffix(release.get("season_suffix", lang))
    if error:
        raise ValueError(error)
    return season_export.plan(entries, out, suffix, check_files=False)


def _episode_paths(project):
    paths = {}
    for entry in project.data.get("episodes", []):
        relative = Path(entry["path"])
        if relative.anchor or ".." in relative.parts or not relative.parts:
            raise ValueError(f"无效的集目录：{relative}")
        eid = entry["id"]
        if eid in paths:
            raise ValueError(f"工程集号重复：{eid}")
        paths[eid] = project.root / relative
    return paths


def _open_episode(project, eid, folder):
    episode = ReadOnlyEpisode.open(project, folder)
    if episode.id != eid or episode.document is None:
        raise ValueError(f"{eid} 的集号对不上或没有已保存的文档")
    return episode


def _direction(episode, display):
    if display.direction != "off":
        return display.direction
    language = get_language(episode.project.languages.get("translation", "")).code
    return _DIRECTIONS.get(language)


def _actor_names(episode, display, name_format):
    book = episode.project.character_book()
    book.set_sources(episode.sources)
    members = [member for member in episode.document.members.values() if member.speaker]
    names = {}
    for direction in dict.fromkeys((display.direction, "simplified", "traditional")):
        rules = replace(display, zh_script=direction).for_document(episode.document)
        names[direction] = [display_name(member, rules, book, name_format) for member in members]
    return names


def export_inputs_sha(episode, *, document_sha: str | None = None) -> str:
    """Fingerprint saved inputs, using the effective options in Episode.build_export."""
    project = episode.project
    settings = episode.settings()
    release = settings["release"]
    ruby = settings["ruby"]
    display = DisplayRules.from_settings(settings)
    template = project.data.get("template") or {}
    fonts, _ = scheme_from_dict(template.get("scheme", {}))
    include_actor = release.get("include_actor", True)
    name_format = release.get("name_format", "short")
    # Source event ledgers and ASS copies supply styles, original tags, times and effects.
    sources = [(src.id, src.format, src.lane, src.lang, Path(src.path).name,
                file_sha(episode.dir / "sources" / f"{src.id}.events.json"),
                _optional_sha(episode.dir / src.copy) if src.format in ("ass", "ssa") and src.copy else None)
               for src in episode.sources.values()]
    inputs = {
        "document": document_sha or file_sha(episode.dir / DOCUMENT_FILE),
        "template": file_sha(project.template_path()) if template else None,
        "direction_fonts": template.get("direction_fonts") or {},
        "annotation_offsets": [fonts.ruby_offset, fonts.pinyin_offset],
        "release": [include_actor, release.get("include_source_comments", False),
                    float(release.get("blur", 0.0)), name_format],
        "ruby": [float(ruby[key]) for key in ("gap", "min_scale", "overhang")] + [
            {kind: {key: ruby["max_width"].get(kind, {}).get(key, default)
                    for key, default in (("enabled", True), ("percent", 150))}
             for kind in ("dialogue", "song")}],
        "pinyin": settings["pinyin"]["mode"],
        "display": asdict(display),
        "template_playres": settings["playres"],
        "playres": episode.effective_playres(),
        "source_inputs": sources,
        "actor_names": _actor_names(episode, display, name_format) if include_actor else [],
        "translation": project.languages.get("translation"),
    }
    encoded = json.dumps(inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_manifest(path):
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"清单路径经过重定向：{path}")
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    manifest = json.loads(original.decode("utf-8-sig"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("episodes"), dict):
        raise ValueError("成品清单缺少有效的 episodes")
    if ("format" in manifest and manifest["format"] != "duosub-delivery-manifest"
            or manifest.get("format_version", 1) != 1):
        raise ValueError("不支持的成品清单格式")
    return manifest, hashlib.sha256(original).hexdigest()


def _recorded_files(manifest):
    files = {}
    for eid, entry in manifest.get("episodes", {}).items():
        if not isinstance(entry, dict) or not isinstance(entry.get("ass"), dict):
            raise ValueError(f"清单 {eid}.ass 应为 JSON 对象")
        for name, metadata in entry["ass"].items():
            relative = Path(name)
            if relative.anchor or ".." in relative.parts or not relative.parts:
                raise ValueError(f"清单成品路径无效：{name}")
            key = relative.as_posix().casefold()
            if key in files or not isinstance(metadata, dict):
                raise ValueError(f"清单成品重复或数据无效：{name}")
            files[key] = (eid, manifest_hash(metadata.get("sha256"), name))
    return files


def _preflight(targets, out, entries, recorded, overwrite_modified):
    protected = [source for entry in entries for source in entry.sources]
    for target in targets:
        path = target.path
        row = target.file
        if row.message:
            continue
        if path.parent != out or path.is_symlink() or path.resolve() != path:
            row.message = "输出路径经过重定向或不在指定目录"
            continue
        try:
            preflight_targets([path], protected)
        except PermissionError as exc:
            row.status, row.message = "refused", str(exc)
            continue
        owner, expected = recorded.get(path.name.casefold(), (row.episode, None))
        if owner != row.episode:
            row.status, row.message = "refused", f"成品清单中此文件属于 {owner}"
            continue
        target.original_sha = _optional_sha(path)
        if target.original_sha is not None and target.original_sha != expected and not overwrite_modified:
            row.status = "refused"
            row.sha256 = target.original_sha
            row.bytes = path.stat().st_size
            row.message = "已有成品与清单不符" if expected else "已有成品未收录在清单中"


def _sections(text):
    sections = {}
    section = None
    misplaced = events = 0
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped.lower()
            if section in _SECTIONS:
                if section in sections:
                    raise ValueError(f"ASS 有重复段：{stripped}")
                sections[section] = []
            continue
        if section in _SECTIONS:
            sections[section].append(line)
        if re.match(r"(?:Dialogue|Comment)\s*:", stripped, re.I):
            events += 1
            misplaced += section != "[events]"
    return sections, events, misplaced


def _verify(staged: Path, ass: AssDocument, record: DeliveryFile):
    actual, record.events, record.misplaced_events = _sections(staged.read_text(encoding="utf-8-sig"))
    fresh, _, _ = _sections(ass.serialize())
    differing = {section: [len(actual.get(section, [])), len(fresh.get(section, []))]
                 for section in _SECTIONS if actual.get(section) != fresh.get(section) or section not in fresh}
    record.sync = differing or "identical"
    if record.misplaced_events:
        raise ValueError(f"有 {record.misplaced_events} 行 Dialogue／Comment 落在 [Events] 以外")
    if differing:
        raise ValueError("与重开工程后导出的文件不同：" + "、".join(differing))


def _snapshot(project, eid, folder):
    hashes = {name: file_sha(folder / name) for name in (DOCUMENT_FILE, EPISODE_FILE)}
    episode = _open_episode(project, eid, folder)
    hashes["export_inputs_sha"] = export_inputs_sha(episode, document_sha=hashes[DOCUMENT_FILE])
    if any(file_sha(folder / name) != hashes[name] for name in (DOCUMENT_FILE, EPISODE_FILE)):
        raise ValueError(f"{eid} 的集文件在读取时已变化，请重新导出")
    return episode, hashes


def _deliver_manifest(project, previous, loaded, targets, info, project_sha):
    episodes = dict(previous.get("episodes", {}))
    for eid, (_, hashes) in loaded.items():
        episodes[eid] = {**hashes, "ass": {}}
    for target in targets:
        record = target.file
        episodes[record.episode]["ass"][target.path.name] = {
            key: getattr(record, key) for key in ("sha256", "bytes", "sync", "misplaced_events", "events")}
    # Legacy entries still use the shared raw hashes from their original delivery.
    if any("export_inputs_sha" not in entry for entry in episodes.values()):
        shared = previous["project"]
    else:
        templates = {}
        if project.data.get("template"):
            path = project.template_path()
            if path.is_relative_to(project.root):
                templates[path.relative_to(project.root).as_posix()] = file_sha(path)
        shared = {PROJECT_FILE: project_sha, "templates": templates}
    result = {**previous, "project": shared, "episodes": episodes, "evidence": previous.get("evidence", {}),
              "format": "duosub-delivery-manifest", "format_version": 1, "duosub": info}
    if result != previous:
        result["created_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return result


def _check_destination(path, digest):
    if path.resolve() != path or path.is_symlink() or _optional_sha(path) != digest:
        raise ValueError(f"核对后输出已变化，请重新导出：{path}")


@contextmanager
def _publication_lock(out):
    out.mkdir(parents=True, exist_ok=True)
    if out.resolve() != out:
        raise ValueError(f"输出目录经过重定向：{out}")
    path = out / ".duosub-delivery-lock"
    try:
        lock = FileLock(path, kind="script")
    except FileLockBusy as exc:
        holder = read_lock_info(path) or {}
        program, pid = holder.get("program"), holder.get("pid")
        if isinstance(program, str) and program and type(pid) is int:
            raise ValueError(f"有另一个导出正在写入这个文件夹（{program}，进程 {pid}）。") from exc
        raise ValueError("有另一个导出正在写入这个文件夹。") from exc
    with lock:
        legacy = out / ".duosub-delivery.lock"
        with suppress(OSError):
            if legacy.resolve() == legacy:
                legacy.rmdir()
        yield


def _publish(out, files):
    """Replace files on the output volume, committing the manifest last."""
    with _publication_lock(out), TemporaryDirectory(prefix=".duosub-delivery-", dir=out) as folder:
        stage = Path(folder)
        prepared = []
        for i, (source, path, previous_sha, new_sha) in enumerate(files):
            _check_destination(path, previous_sha)
            if new_sha == previous_sha:
                continue
            new, backup = stage / f"{i}.new", stage / f"{i}.old"
            shutil.copyfile(source, new)
            if previous_sha is not None:
                shutil.copy2(path, backup)
                if file_sha(backup) != previous_sha:
                    raise ValueError(f"核对后输出已变化，请重新导出：{path}")
            prepared.append((new, path, backup, previous_sha, new_sha))
        published = []
        try:
            for new, path, backup, previous_sha, new_sha in prepared:
                _check_destination(path, previous_sha)
                os.replace(new, path)
                published.append((path, backup, previous_sha, new_sha))
        except (OSError, ValueError, KeyboardInterrupt) as exc:
            rollback_errors = []
            for path, backup, previous_sha, new_sha in reversed(published):
                try:
                    _check_destination(path, new_sha)
                    if previous_sha is None:
                        path.unlink()
                    else:
                        os.replace(backup, path)
                except (OSError, ValueError) as rollback_error:
                    rollback_errors.append(str(rollback_error))
            if rollback_errors:
                raise ValueError(f"{exc}；回退失败：{'；'.join(rollback_errors)}") from exc
            raise


def _staged_delivery(project, previous, targets, paths, manifest_path, manifest_sha, executable, info):
    loaded = {}
    with TemporaryDirectory(prefix="duosub-delivery-") as folder:
        stage = Path(folder)
        for target in targets:
            row = target.file
            if row.episode not in loaded:
                loaded[row.episode] = _snapshot(project, row.episode, paths[row.episode])
            episode, _ = loaded[row.episode]
            ass, _ = episode.build_export(zh_direction=target.override_direction)
            path = stage / target.path.name
            ass.save(path)
            if executable is not None:
                sources = [AssDocument.load(episode.dir / src.copy) for src in episode.sources.values()
                           if src.format in ("ass", "ssa") and (episode.dir / src.copy).is_file()]
                result = batch.EpisodeResult(episode.id, "完成")
                batch.embed_fonts(path, sources, executable, result, strict=True, scratch=stage)
                unresolved = sorted(result.fonts_missing.keys() - set(result.fonts_recovered))
                if unresolved and not (result.fonts_embedded or result.fonts_recovered):
                    raise ValueError("assfonts 无法内嵌所需字体：" + "、".join(unresolved))
                if unresolved:
                    result.warnings.append("未能内嵌的字体：" + "、".join(unresolved))
                row.message = "；".join(result.warnings)

        # Re-open from disk, including project settings, the character book and episode sources.
        fresh_sha = file_sha(project.root / PROJECT_FILE)
        fresh = ReadOnlyProject.open(project.root)
        fresh_paths = _episode_paths(fresh)
        if fresh_paths != paths:
            raise ValueError("工程集索引在导出期间已变化，请重新导出")
        selected = {target.file.episode for target in targets}
        fresh_entries = [entry for entry in season_export.season_entries(fresh) if entry.eid in selected]
        fresh_plan = [(item.eid, item.target, item.direction) for item in
                      _season_plan(fresh, fresh_entries, manifest_path.parent) if item.target is not None]
        if fresh_plan != [(target.file.episode, target.path, target.override_direction) for target in targets]:
            raise ValueError("发布设置在导出期间已变化，请重新导出")
        reloaded = {}
        for target in targets:
            row = target.file
            if row.episode not in reloaded:
                reloaded[row.episode] = _snapshot(fresh, row.episode, fresh_paths[row.episode])
            episode, hashes = reloaded[row.episode]
            if hashes["export_inputs_sha"] != loaded[row.episode][1]["export_inputs_sha"]:
                raise ValueError(f"{row.episode} 的导出输入在导出期间已变化，请重新导出")
            ass, _ = episode.build_export(zh_direction=target.override_direction)
            path = stage / target.path.name
            _verify(path, ass, row)
            row.sha256, row.bytes = file_sha(path), path.stat().st_size
        if file_sha(project.root / PROJECT_FILE) != fresh_sha:
            raise ValueError("工程设置在复核期间已变化，请重新导出")

        manifest = _deliver_manifest(fresh, previous, reloaded, targets, info, fresh_sha)
        staged_manifest = stage / MANIFEST_NAME
        staged_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8", newline="\n")
        files = [(stage / target.path.name, target.path, target.original_sha, target.file.sha256)
                 for target in targets]
        files.append((staged_manifest, manifest_path, manifest_sha, file_sha(staged_manifest)))
        _publish(manifest_path.parent, files)


def export_season(project, selected, out, *, embed_fonts, overwrite_modified, info):
    """Return an exit code and one delivery record per planned file."""
    out = out.resolve()
    if out.is_relative_to(project.root.resolve()):
        raise ValueError("输出文件夹必须在工程目录之外")
    if out.exists() and not out.is_dir():
        raise ValueError(f"输出路径不是文件夹：{out}")
    paths = _episode_paths(project)
    entries = season_export.season_entries(project)
    chosen = [entry for entry in entries if entry.eid in selected]
    targets = []
    for item in _season_plan(project, chosen, out):
        path = item.target
        if path is None:
            continue
        direction = item.direction
        if direction is None:
            episode = ReadOnlyEpisode(project, paths[item.eid], read_json(paths[item.eid] / EPISODE_FILE))
            direction = _direction(episode, DisplayRules.from_settings(episode.settings()))
        row = DeliveryFile(item.eid, direction, str(path))
        if item.duplicate_of:
            row.message = f"和 {item.duplicate_of} 的输出文件同名"
        targets.append(_Target(row, path, item.direction))

    if not targets:
        raise ValueError("没有可以导出的集（都还没有合并）")
    records = [target.file for target in targets]
    manifest_path = out / MANIFEST_NAME
    try:
        previous, manifest_sha = _read_manifest(manifest_path)
        _preflight(targets, out, entries, _recorded_files(previous), overwrite_modified)
        if any(row.message for row in records):
            code = 2 if any(row.message and row.status == "error" for row in records) else 1
            for row in records:
                if not row.message:
                    row.status = "refused" if code == 1 else "error"
                    row.message = "整次导出未写入"
            return code, records
        executable = None
        if embed_fonts:
            configured = local_value("SUBKIT_ASSFONTS", "assfonts")
            found = shutil.which(configured) if configured else None
            if found is None:
                raise ValueError("找不到 assfonts，请设置 SUBKIT_ASSFONTS 或用 --no-embed-fonts")
            executable = Path(found).resolve()
        _staged_delivery(project, previous, targets, paths, manifest_path, manifest_sha, executable, info)
    except (OSError, ValueError, KeyError) as exc:
        for row in records:
            row.status, row.message = "error", str(exc)
        return 2, records
    for target in targets:
        target.file.status = "unchanged" if target.original_sha == target.file.sha256 else "written"
    return 0, records
