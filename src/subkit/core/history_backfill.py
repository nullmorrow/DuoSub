"""Recover pre-history text versions from saved snapshots and exact changeset matches."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import TYPE_CHECKING, Iterable

from ..model.document import Document, Member
from ..model.serialize import document_from_json, read_json
from .changeset import Change, Changeset, changeset_backup_label, parse_changeset
from .editor_text import editing_text
from .text_history import Writer, _EARLIEST, _now, _record, _record_time, _text_record, text_hash
from .text_origin import CHANGED, TextOrigins, current_text
from .workspace import select_episode_entries

if TYPE_CHECKING:
    from .workspace import Episode


_BACKUP_NAME = re.compile(r"document-(\d{8})(?:-(\d{6}))?-(.+)\.json")


@dataclass(frozen=True)
class SkippedFile:
    path: str
    reason: str


@dataclass(frozen=True)
class BackfillChangeset:
    path: Path
    changeset: Changeset
    sha: str


@dataclass
class BackfillChangesets:
    files: list[BackfillChangeset] = field(default_factory=list)
    skipped: list[SkippedFile] = field(default_factory=list)


@dataclass
class BackfillInterval:
    label: str
    matched: int = 0
    unmatched: int = 0
    records: list[dict] = field(default_factory=list)


@dataclass
class BackfillPlan:
    episode: str
    backups: list[str] = field(default_factory=list)
    changesets: list[str] = field(default_factory=list)
    skipped_backups: list[SkippedFile] = field(default_factory=list)
    intervals: list[BackfillInterval] = field(default_factory=list)
    before_oldest: list[dict] = field(default_factory=list)
    batches: list[dict] = field(default_factory=list)


def report_lines(plans: Iterable[BackfillPlan], written: int | None = None) -> list[str]:
    """Format the human-readable counts shared by the CLI and dialog."""
    lines = []
    matched = unmatched = before_oldest = 0
    for plan in plans:
        lines.append(plan.episode)
        for item in plan.intervals:
            label = item.label.replace("\r", r"\r").replace("\n", r"\n")
            lines.append(f"  「{label}」之后：对上 {item.matched}，对不上 {item.unmatched}")
            matched += item.matched
            unmatched += item.unmatched
        count = len(plan.before_oldest)
        before_oldest += count
        lines.append(f"  最早的备份之前：来源不详 {count}")
    lines.append(f"合计：对上 {matched}，对不上 {unmatched}，来源不详（最早的备份之前） {before_oldest}")
    if written is not None:
        lines.append(f"已写入 {written} 条回填记录")
    return lines


def load_backfill_changesets(directories: Iterable[Path]) -> BackfillChangesets:
    """Read each candidate once. Other valid JSON formats are outside the search."""
    result = BackfillChangesets()
    paths = set()
    for directory in directories:
        root = Path(directory).resolve()
        if not root.is_dir():
            result.skipped.append(SkippedFile(str(root), "找不到变更单目录"))
            continue
        paths.update(path.resolve() for path in root.rglob("*.json") if path.is_file())

    for path in sorted(paths, key=Path.as_posix):
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
            data = json.loads(text)
            if isinstance(data, dict) and data.get("format") == "duosub-changeset":
                result.files.append(BackfillChangeset(path, parse_changeset(text), hashlib.sha256(raw).hexdigest()))
        except (OSError, ValueError) as exc:
            result.skipped.append(SkippedFile(str(path), str(exc)))
    return result


def _backup_time(path: Path, mtime: float) -> tuple[datetime, str]:
    match = _BACKUP_NAME.fullmatch(path.name)
    if match is not None:
        date, time, label = match.groups()
        try:
            return datetime.strptime(date + (time or "000000"), "%Y%m%d%H%M%S").astimezone(), label
        except ValueError:
            pass
    return datetime.fromtimestamp(mtime, timezone.utc).astimezone(), path.stem


def _backups(episode, plan, cutoff):
    paths = []
    for path in sorted((episode.dir / "journal" / "backups").glob("*.json")):
        try:
            stat = path.stat()
            at, label = _backup_time(path, stat.st_mtime)
        except (OSError, ValueError) as exc:
            plan.skipped_backups.append(SkippedFile(path.name, str(exc)))
            continue
        if cutoff is None or at <= cutoff:
            paths.append((at, stat.st_mtime_ns, path, label))
    for at, _, path, label in sorted(paths):
        try:
            data = read_json(path)
            doc = document_from_json(data)
        except (OSError, ValueError, AttributeError, TypeError, KeyError, OverflowError) as exc:
            plan.skipped_backups.append(SkippedFile(path.name, str(exc)))
            continue
        plan.backups.append(path.name)
        yield doc, path.name, at.isoformat(timespec="seconds"), label


def _changes_by_text(episode, files) -> dict[tuple, tuple[BackfillChangeset, Change]]:
    matches = {}
    selectors = {}
    for file in files:
        label = changeset_backup_label(file.changeset.label)
        for change in file.changeset.changes:
            if "text" not in change.values:
                continue
            if change.episode not in selectors:
                try:
                    entry, = select_episode_entries(episode.project, change.episode)
                except ValueError:
                    selectors[change.episode] = None
                else:
                    selectors[change.episode] = entry["id"]
            if selectors[change.episode] == episode.id:
                key = label, change.member, change.expect["text"], change.values["text"]
                matches.setdefault(key, (file, change))
    return matches


def _boundary(records):
    """The baseline bounds saved snapshots. An edit can predate the flush that wrote it."""
    cutoff = None
    first_text = {}
    for record in records:
        kind = record.get("type")
        if record.get("backfilled") or kind not in ("baseline", "text"):
            continue
        if kind == "text" and record.get("member") is not None:
            first_text.setdefault(record["member"], record.get("before"))
        at = _record_time(record)
        if at != _EARLIEST and (cutoff is None or at < cutoff):
            cutoff = at
    return cutoff, first_text


def _boundary_members(current: Document, previous: Document, first_text: dict) -> dict:
    """Pair each member with a text override when the live boundary has no saved runs."""
    members = {}
    for mid, old in previous.members.items():
        member = current.members.get(mid)
        if mid not in first_text:
            if member is not None:
                members[mid] = member, None
        elif (before := first_text[mid]) is not None:
            if current_text(old) == before:
                members[mid] = old, None
            elif member is not None and current_text(member) == before:
                members[mid] = member, None
            else:
                members[mid] = member or old, before
    return members


def _existing_keys(records) -> set[tuple]:
    return {_record_key(record) for record in records if record.get("type") == "text" and record.get("backfilled")}


def _record_key(record):
    return record.get("backup", ""), record["member"], text_hash(record["after"])


def _before_oldest(episode, doc, at, existing):
    origins = TextOrigins(doc, episode.sources)
    writer = Writer(by="unknown")
    for mid, member in doc.members.items():
        if origins.status(mid) != CHANGED:
            continue
        visible = current_text(member)
        if ("", mid, text_hash(visible)) not in existing:
            yield _text_record(episode.id, at, "最早的备份之前，来源不详", None, member, None, visible, writer,
                               backup="", backfilled=True, **{"from": []})


def _interval(episode, snapshot, after, matches, batches, existing):
    doc, backup, at, label = snapshot
    result = BackfillInterval(label)
    for mid, (member, override) in after.items():
        old = doc.members.get(mid)
        if old is None:
            continue
        new_text = editing_text(member) if override is None else override
        old_text = editing_text(old)
        if old_text == new_text:
            continue
        visible = current_text(member) if override is None else override
        if (backup, mid, text_hash(visible)) in existing:
            continue
        match = matches.get((label, mid, old_text, new_text))
        batch_id = None
        if match is None:
            writer = Writer(by="unknown")
            op = f"在「{label}」这一批前后，来源不详（可能是手改或其他工具）"
            result.unmatched += 1
        else:
            file, change = match
            changeset = file.changeset
            writer = Writer(tool="改动集", author=changeset.author, reasons={mid: change.reason},
                            confidences={mid: change.confidence}, changes={mid: change.id})
            if file.path not in batches:
                batches[file.path] = _record("batch", at, label=changeset.batch or changeset.label,
                                             by="tool", tool="改动集", author=changeset.author,
                                             changeset_sha=file.sha, backfilled=True)
            batch_id = batches[file.path]["id"]
            op = changeset.label
            result.matched += 1
        record = _text_record(episode.id, at, op, old, member, current_text(old), visible, writer,
                              batch=batch_id, backup=backup, backfilled=True, **{"from": []})
        if override is not None:
            # A live record can prove the earlier text without preserving its source identities.
            record.update(runs=None if visible else [], src_events=[])
        result.records.append(record)
    return result


def plan_backfill(episode: Episode, changesets: BackfillChangesets) -> BackfillPlan:
    """Plan the new records for one episode without writing project files."""
    plan = BackfillPlan(episode.id)
    if episode.document is None:
        return plan
    root = episode.project.root.resolve()
    plan.changesets = [str(file.path.relative_to(root) if file.path.is_relative_to(root) else file.path)
                      for file in changesets.files]
    records = episode.text_history.records
    cutoff, first_text = _boundary(records)
    snapshots = _backups(episode, plan, cutoff)
    previous = next(snapshots, None)
    if previous is None:
        return plan

    existing = _existing_keys(records)
    plan.before_oldest = list(_before_oldest(episode, previous[0], previous[2], existing))
    matches = _changes_by_text(episode, changesets.files)
    batches = {}
    for snapshot in snapshots:
        after = {mid: (member, None) for mid, member in snapshot[0].members.items()}
        plan.intervals.append(_interval(episode, previous, after, matches, batches, existing))
        previous = snapshot
    after = _boundary_members(episode.document, previous[0], first_text)
    plan.intervals.append(_interval(episode, previous, after, matches, batches, existing))
    plan.batches = list(batches.values())
    return plan


def write_backfill(episode: Episode, plan: BackfillPlan) -> int:
    """Append only new backfill records, leaving any unsaved editor records pending."""
    if plan.episode != episode.id:
        raise ValueError("回填计划的集号与当前集不符")
    if not (plan.before_oldest or any(interval.records for interval in plan.intervals)):
        return 0
    history = episode.text_history
    existing = _existing_keys(history.records)
    records = [record for record in plan.before_oldest if _record_key(record) not in existing]
    records.extend(record for interval in plan.intervals for record in interval.records
                   if _record_key(record) not in existing)
    if not records:
        return 0
    batches = {batch["id"]: batch for batch in plan.batches}
    block = [_record("backfill", _now(), label="回填", backups=plan.backups, changesets=plan.changesets)]
    for record in records:
        batch = batches.pop(record.get("batch"), None)
        if batch is not None and history.record(batch["id"]) is None:
            block.append(batch)
        block.append(record)
    history.append_backfill(block, episode.document)
    return len(records)
