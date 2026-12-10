"""Recover pre-history text versions from saved snapshots and exact changeset matches."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

from ..model.document import Document, Member
from ..model.serialize import document_from_json, read_json
from .backups import BACKFILL_BACKUP_NAME, parse_backfill_backup_name
from .changeset import Change, Changeset, changeset_backup_label, parse_changeset
from .editor_text import editing_text
from .text_history import Writer, _EARLIEST, _now, _record, _record_time, _text_record, text_hash
from .text_origin import CHANGED, NEW, TextOrigins, current_text
from .workspace import select_episode_entries

if TYPE_CHECKING:
    from .workspace import Episode


_OLDEST = "（最早的备份之前）"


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
    created: int = 0
    records: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class AttributionManifest:
    path: Path
    sha256: str
    intervals: list[dict]

    def provenance(self, root: Path) -> dict:
        path = self.path.relative_to(root) if self.path.is_relative_to(root) else self.path
        return {"file": str(path), "sha256": self.sha256}


@dataclass
class AttributionCounts:
    attributed: int = 0
    by_batch: int = 0
    by_list: int = 0
    unchanged_lines: int = 0
    kept_changeset: int = 0
    reattributed: int = 0


@dataclass
class BackfillPlan:
    episode: str
    backups: list[str] = field(default_factory=list)
    changesets: list[str] = field(default_factory=list)
    skipped_backups: list[SkippedFile] = field(default_factory=list)
    intervals: list[BackfillInterval] = field(default_factory=list)
    before_oldest: list[dict] = field(default_factory=list)
    batches: list[dict] = field(default_factory=list)
    attribution: AttributionCounts = field(default_factory=AttributionCounts)
    attribution_blocks: list[tuple[dict, list[dict]]] = field(default_factory=list)
    matched_attribution_intervals: set[tuple[int, int]] = field(default_factory=set)
    unchanged_details: list[str] = field(default_factory=list)
    written_attributions: int = 0
    manifest: dict | None = None

    @property
    def created(self) -> int:
        return sum(item.created for item in self.intervals)

    @property
    def has_records(self) -> bool:
        return bool(self.before_oldest or self.attribution_blocks or any(item.records for item in self.intervals))


def _created_count(count: int) -> str:
    return f"，新建的行 {count}" if count else ""


def _attribution_counts(counts: AttributionCounts, *, episode: bool = False) -> str:
    parts = []
    if counts.attributed:
        number = f"{counts.attributed} 条"
        if episode:
            evidence = [f"{label} {count}" for label, count in
                        (("按批次归属", counts.by_batch), ("对上清单", counts.by_list)) if count]
            number += "（" + "，".join(evidence) + "）"
        parts.append(number)
    for label, count in (("点名但这一段没改", counts.unchanged_lines),
                         ("已对上变更单不覆盖", counts.kept_changeset), ("改了归属", counts.reattributed)):
        if count:
            parts.append(f"{label} {count}")
    return "；".join(parts)


def _report_text(text: str) -> str:
    return text.replace("\r", r"\r").replace("\n", r"\n")


def episode_report_lines(plan: BackfillPlan) -> list[str]:
    lines = [plan.episode]
    for item in plan.intervals:
        label = _report_text(item.label)
        lines.append(f"  「{label}」之后：对上 {item.matched}，对不上 {item.unmatched}" + _created_count(item.created))
    lines.append(f"  最早的备份之前：来源不详 {len(plan.before_oldest)}")
    attribution = _attribution_counts(plan.attribution, episode=True)
    if attribution:
        lines.append(f"  归属：{attribution}")
        lines.extend(f"    点名但这一段没改：{_report_text(line)}" for line in plan.unchanged_details)
    return lines


def report_lines(plans: Iterable[BackfillPlan], written: int | None = None, *,
                 unknown_backups: Iterable[str] = ()) -> list[str]:
    """Format the human-readable counts shared by the CLI and dialog."""
    plans = list(plans)
    lines = [line for plan in plans for line in episode_report_lines(plan)]
    matched = sum(item.matched for plan in plans for item in plan.intervals)
    unmatched = sum(item.unmatched for plan in plans for item in plan.intervals)
    before_oldest = sum(len(plan.before_oldest) for plan in plans)
    lines.append(f"合计：对上 {matched}，对不上 {unmatched}，来源不详（最早的备份之前） {before_oldest}"
                 + _created_count(sum(plan.created for plan in plans)))
    if any(plan.manifest for plan in plans):
        totals = AttributionCounts(**{
            key: sum(getattr(plan.attribution, key) for plan in plans) for key in vars(AttributionCounts())
        })
        lines.append("归属合计：" + (_attribution_counts(totals) or "0 条"))
    lines.extend(f"清单里的备份「{_report_text(backup)}」在工程里找不到" for backup in unknown_backups)
    if written is not None:
        lines.append(f"已写入 {written} 条回填记录")
        attributed = sum(plan.written_attributions for plan in plans)
        if attributed:
            lines.append(f"已写入 {attributed} 条归属记录")
    return lines


def _nonblank(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _optional_strings(data: dict, *keys: str) -> bool:
    return all(data.get(key) is None or isinstance(data[key], str) for key in keys)


def _valid_attribution_line(line) -> bool:
    return (isinstance(line, dict) and _nonblank(line.get("episode"))
            and (_nonblank(line.get("member")) or (_nonblank(line.get("group")) and _nonblank(line.get("lane"))))
            and _optional_strings(line, "member", "group", "lane", "reason", "after")
            and isinstance(line.get("neighbours", False), bool))


def load_attribution(path: Path) -> AttributionManifest:
    """Validate the entire UTF-8 manifest before planning any writes."""
    path = Path(path)
    message = f"无法识别的归属清单：{path}"
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(message) from exc
    if (not isinstance(data, dict) or data.get("format") != "duosub-attribution"
            or type(data.get("version")) is not int or data["version"] != 1
            or not isinstance(data.get("intervals"), list) or not _optional_strings(data, "author", "tool")):
        raise ValueError(message)
    defaults = {"author": data.get("author"), "tool": data.get("tool"), "by": "tool", "scope": "listed"}
    intervals = []
    for entry in data["intervals"]:
        if not isinstance(entry, dict):
            raise ValueError(message)
        interval = {**defaults, **entry}
        by, scope, lines = interval["by"], interval["scope"], interval.get("lines")
        if by not in ("tool", "unknown"):
            raise ValueError(f"归属清单不能写 by={by}")
        episodes = interval.get("episodes", [])
        if (not _nonblank(interval.get("backup")) or not _nonblank(interval.get("batch"))
                or not _optional_strings(interval, "author", "tool", "reason")
                or not isinstance(episodes, list) or not all(map(_nonblank, episodes))
                or scope not in ("listed", "interval")
                or (scope == "listed" and (not isinstance(lines, list) or not lines
                                          or not all(map(_valid_attribution_line, lines))))):
            raise ValueError(message)
        intervals.append(interval)
    return AttributionManifest(path.resolve(), hashlib.sha256(raw).hexdigest(), intervals)


def unknown_attribution_backups(manifests: Iterable[AttributionManifest], plans: Iterable[BackfillPlan]) -> list[str]:
    matched = {key for plan in plans for key in plan.matched_attribution_intervals}
    return list(dict.fromkeys(interval["backup"] for i, manifest in enumerate(manifests)
                              for j, interval in enumerate(manifest.intervals) if (i, j) not in matched))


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
    parsed = parse_backfill_backup_name(path.name, allow_date_only=True)
    if parsed is not None:
        at, label = parsed
        return at.astimezone(), label
    return datetime.fromtimestamp(mtime, timezone.utc).astimezone(), path.stem


def _backups(episode, plan, cutoff, known_names):
    paths = []
    for path in sorted((episode.dir / "journal" / "backups").glob("*.json")):
        try:
            stat = path.stat()
            at, label = _backup_time(path, stat.st_mtime)
        except (OSError, ValueError) as exc:
            plan.skipped_backups.append(SkippedFile(path.name, str(exc)))
            continue
        known_names.update((path.name, label))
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


def _boundary_members(current: Document, previous: Document, first_text: dict,
                      baseline_members: dict | None) -> dict:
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
    for mid, member in current.members.items():
        if mid in previous.members:
            continue
        if mid in first_text:
            if (before := first_text[mid]) is not None:
                members[mid] = member, before if current_text(member) != before else None
        elif baseline_members is None or mid in baseline_members:
            members[mid] = member, None
    return members


def _existing_keys(records) -> set[tuple]:
    return {_record_key(record) for record in records if record.get("type") == "text" and record.get("backfilled")}


def _record_key(record):
    return record.get("backup", ""), record["member"], text_hash(record["after"])


def _before_oldest(episode, doc, at, existing):
    origins = TextOrigins(doc, episode.sources)
    writer = Writer(by="unknown")
    for mid, member in doc.members.items():
        status = origins.status(mid)
        if status not in (CHANGED, NEW):
            continue
        visible = current_text(member)
        if ("", mid, text_hash(visible)) not in existing:
            op = "最早的备份之前，新增，来源不详" if status == NEW else "最早的备份之前，来源不详"
            yield _text_record(episode.id, at, op, None, member, None, visible, writer,
                               backup="", backfilled=True, **({"created": True} if status == NEW else {}),
                               **{"from": []})


def _interval(episode, snapshot, after, matches, batches, existing):
    doc, backup, at, label = snapshot
    result = BackfillInterval(label)
    for mid, (member, override) in after.items():
        old = doc.members.get(mid)
        new_text = editing_text(member) if override is None else override
        old_text = editing_text(old) if old is not None else None
        visible = current_text(member) if override is None else override
        if old_text == new_text or (old is None and not visible) or (backup, mid, text_hash(visible)) in existing:
            continue
        batch_id = None
        if old is None:
            writer = Writer(by="unknown")
            op = f"在「{label}」这一批前后新增，来源不详"
            result.created += 1
        elif (match := matches.get((label, mid, old_text, new_text))) is None:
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
        before = current_text(old) if old is not None else None
        record = _text_record(episode.id, at, op, old, member, before, visible, writer,
                              batch=batch_id, backup=backup, backfilled=True,
                              **({"created": True} if old is None else {}), **{"from": []})
        if override is not None:
            # A live record can prove the earlier text without preserving its source identities.
            record.update(runs=None if visible else [], src_events=[])
        result.records.append(record)
    return result


def _batch_key(batch):
    return tuple(batch.get(field) for field in ("label", "by", "tool", "author"))


def _attribution_key(target, batch):
    return target, batch["label"], batch.get("tool"), batch.get("author")


class _AttributionIndex:
    def __init__(self, records):
        self.by_batch = {record["id"]: record for record in records
                         if record.get("type") == "batch" and record.get("attributed")}
        self.batches = {_batch_key(record): record for record in self.by_batch.values()}
        self.keys = set()
        self.targets = set()
        for record in records:
            if record.get("type") == "attribution" and (batch := self.by_batch.get(record.get("batch"))):
                self.add(record["target"], batch)

    def add(self, target, batch):
        self.keys.add(_attribution_key(target, batch))
        self.targets.add(target)

    def batch_for(self, batch):
        return self.batches.setdefault(_batch_key(batch), batch)


def _neighbours(doc, group, lane):
    try:
        index = doc.group_index(group)
    except KeyError:
        return
    for indices in (range(index - 1, -1, -1), range(index + 1, len(doc.groups))):
        for i in indices:
            neighbour = doc.groups[i]
            if doc.members_of(neighbour, lane=lane):
                yield neighbour.id, lane
                break


def _listed_matches(doc, lines, candidates, plan):
    by_member, by_group = defaultdict(list), defaultdict(list)
    for record in candidates:
        by_member[record["member"]].append(record)
        by_group[record["group"], record["lane"]].append(record)
    matched = {}
    for line in lines:
        mid, gid, lane = (line.get(key) for key in ("member", "group", "lane"))
        named = [*by_member[mid], *by_group[gid, lane]]
        member = doc.members.get(mid) if doc is not None else None
        if member is not None:
            gid, lane = member.group, member.lane
        elif named and mid:
            gid, lane = named[0]["group"], named[0]["lane"]
        nearby = []
        if line.get("neighbours") and doc is not None and gid and lane:
            nearby = [record for key in _neighbours(doc, gid, lane) for record in by_group[key]]
        if not (named or nearby):
            plan.attribution.unchanged_lines += 1
            plan.unchanged_details.append(" · ".join(part for part in (plan.episode, gid or mid, lane) if part))
        for direct, records in ((True, named), (False, nearby)):
            for record in records:
                exact = line.get("after") == record["after"]
                priority = direct, exact
                previous = matched.get(record["id"])
                if previous is None or previous[2] < priority:
                    matched[record["id"]] = record, line, priority
    return [(record, line) for record, line, _ in matched.values()]


class _AttributionPlanner:
    def __init__(self, episode, plan, manifests, records):
        self.plan = plan
        self.index = _AttributionIndex(records)
        self.existing = defaultdict(list)
        for record in records:
            if record.get("type") == "text" and record.get("backfilled"):
                self.existing[record.get("backup", "")].append(record)

        selectors = {}

        def selected(selector):
            if selector not in selectors:
                try:
                    entry, = select_episode_entries(episode.project, selector)
                except ValueError:
                    selectors[selector] = False
                else:
                    selectors[selector] = entry["id"] == episode.id
            return selectors[selector]

        root = episode.project.root.resolve()
        self.intervals = []
        self.blocks = []
        for i, manifest in enumerate(manifests):
            provenance = manifest.provenance(root)
            output = []
            self.blocks.append((provenance, output))
            for j, interval in enumerate(manifest.intervals):
                if "episodes" in interval and not any(map(selected, interval["episodes"])):
                    continue
                listed = interval["scope"] == "listed"
                lines = [line for line in interval["lines"] if selected(line["episode"])] if listed else None
                self.intervals.append(((i, j), interval, lines, provenance, output))

    def for_snapshot(self, doc, backup, at, label, new_records):
        candidates = [*self.existing.pop(backup, ()), *new_records]
        for identity, interval, lines, provenance, output in self.intervals:
            if interval["backup"] not in (backup, label):
                continue
            self.plan.matched_attribution_intervals.add(identity)
            if lines is None:
                matches = ((record, {}) for record in candidates)
            else:
                matches = _listed_matches(doc, lines, candidates, self.plan)
            batch_fields = {key: interval[key] for key in ("by", "tool", "author")}
            batch_fields["label"] = interval["batch"]
            batch = self.index.batches.get(_batch_key(batch_fields))
            for target, line in matches:
                # The original tool record is authoritative. A prior attribution can be superseded.
                if target.get("by") != "unknown":
                    if target.get("by") == "tool":
                        self.plan.attribution.kept_changeset += 1
                    continue
                key = _attribution_key(target["id"], batch_fields)
                if key in self.index.keys:
                    continue
                if batch is None:
                    batch = _record("batch", at, **batch_fields, backfilled=True, attributed=True)
                    self.index.batch_for(batch)
                    self.plan.batches.append(batch)
                counts = self.plan.attribution
                if target["id"] in self.index.targets:
                    counts.reattributed += 1
                self.index.add(target["id"], batch)
                evidence = "list_text" if line.get("after") == target["after"] else "batch"
                counts.attributed += 1
                if evidence == "list_text":
                    counts.by_list += 1
                else:
                    counts.by_batch += 1
                output.append(_record(
                    "attribution", _now(), target=target["id"], episode=target["episode"], member=target["member"],
                    by=batch["by"], tool=batch["tool"], author=batch["author"], batch=batch["id"],
                    reason=line.get("reason") if line.get("reason") is not None else interval.get("reason"),
                    scope=interval["scope"], evidence=evidence, manifest=provenance,
                ))

    def finish(self, known_names):
        for identity, interval, _, _, _ in self.intervals:
            if interval["backup"] in known_names:
                self.plan.matched_attribution_intervals.add(identity)
        # Exact selectors can still annotate records if their original backups were archived.
        for backup, records in list(self.existing.items()):
            match = BACKFILL_BACKUP_NAME.fullmatch(backup)
            label = match[3] if match else Path(backup).stem if backup else _OLDEST
            self.for_snapshot(None, backup, records[0]["at"], label, ())
        self.plan.attribution_blocks = [(manifest, records) for manifest, records in self.blocks if records]


def plan_backfill(episode: Episode, changesets: BackfillChangesets,
                  manifests: Iterable[AttributionManifest] = ()) -> BackfillPlan:
    """Plan the new records for one episode without writing project files."""
    plan = BackfillPlan(episode.id)
    root = episode.project.root.resolve()
    manifests = tuple(manifests)
    if manifests:
        plan.manifest = manifests[0].provenance(root)
    if episode.document is None:
        return plan
    plan.changesets = [str(file.path.relative_to(root) if file.path.is_relative_to(root) else file.path)
                       for file in changesets.files]
    records = episode.text_history.records
    attribution = _AttributionPlanner(episode, plan, manifests, records) if manifests else None
    cutoff, first_text = _boundary(records)
    known_names = set()
    snapshots = _backups(episode, plan, cutoff, known_names)
    previous = next(snapshots, None)
    if previous is not None:
        existing = _existing_keys(records)
        plan.before_oldest = list(_before_oldest(episode, previous[0], previous[2], existing))
        if attribution is not None:
            attribution.for_snapshot(previous[0], "", previous[2], _OLDEST, plan.before_oldest)
        matches = _changes_by_text(episode, changesets.files)
        batches = {}
        for snapshot in snapshots:
            after = {mid: (member, None) for mid, member in snapshot[0].members.items()}
            interval = _interval(episode, previous, after, matches, batches, existing)
            plan.intervals.append(interval)
            if attribution is not None:
                attribution.for_snapshot(snapshot[0], previous[1], previous[2], previous[3], interval.records)
            previous = snapshot
        baseline = next((record.get("members") for record in records if record.get("type") == "baseline"), None)
        after = _boundary_members(episode.document, previous[0], first_text, baseline if cutoff is not None else None)
        interval = _interval(episode, previous, after, matches, batches, existing)
        plan.intervals.append(interval)
        if attribution is not None:
            attribution.for_snapshot(episode.document, previous[1], previous[2], previous[3], interval.records)
        plan.batches.extend(batches.values())
    if attribution is not None:
        attribution.finish(known_names)
    return plan


def write_backfill(episode: Episode, plan: BackfillPlan) -> int:
    """Append only new backfill records, leaving any unsaved editor records pending."""
    if plan.episode != episode.id:
        raise ValueError("回填计划的集号与当前集不符")
    plan.written_attributions = 0
    if not plan.has_records:
        return 0
    history = episode.text_history
    saved = history.records
    targets = {_record_key(record): record for record in saved
               if record.get("type") == "text" and record.get("backfilled")}
    records, remapped = [], {}
    planned_texts = [*plan.before_oldest, *(record for item in plan.intervals for record in item.records)]
    for record in planned_texts:
        key = _record_key(record)
        if key in targets:
            remapped[record["id"]] = targets[key]
        else:
            records.append(record)
            targets[key] = record

    batches = {batch["id"]: batch for batch in plan.batches}
    block = []
    block_manifest = None
    emitted = set()

    def start_block(manifest):
        nonlocal block_manifest
        block_manifest = manifest
        fields = {"attribution": manifest} if manifest is not None else {}
        block.append(_record("backfill", _now(), label="回填", backups=plan.backups, changesets=plan.changesets,
                             **fields))

    def append(record, batch):
        if batch is not None and batch["id"] not in emitted and history.record(batch["id"]) is None:
            emitted.add(batch["id"])
            block.append(batch)
        block.append(record)

    if records:
        start_block(plan.attribution_blocks[0][0] if plan.attribution_blocks else plan.manifest)
        for record in records:
            append(record, batches.get(record.get("batch")))

    written = 0
    if plan.attribution_blocks:
        index = _AttributionIndex(saved)
        for manifest, planned in plan.attribution_blocks:
            pending = []
            for record in planned:
                original_batch = batches.get(record["batch"]) or index.by_batch[record["batch"]]
                target = remapped.get(record["target"])
                target_id = target["id"] if target is not None else record["target"]
                if (target is not None and target.get("by") != "unknown"
                        or _attribution_key(target_id, original_batch) in index.keys):
                    continue
                batch = index.batch_for(original_batch)
                index.add(target_id, batch)
                pending.append(({**record, "target": target_id, "batch": batch["id"]}, batch))
            if pending:
                if not block or block_manifest != manifest:
                    start_block(manifest)
                for record, batch in pending:
                    append(record, batch)
                written += len(pending)
    if block:
        history.append_backfill(block, episode.document)
        plan.written_attributions = written
    return len(records)
