"""Per-episode text history. Document snapshots remain the source of undo and redo."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import warnings
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping

from ..model.document import Comment, Document, Member
from ..model.ids import new_id
from ..model.serialize import run_to_json
from . import text_origin
from .backups import parse_backfill_backup_name
from .text_origin import current_text

if TYPE_CHECKING:
    from .ops import Editor, Transaction

FORMAT = "duosub-history"
FORMAT_VERSION = 1
WRITERS = ("manual", "tool", "restore", "unknown")
BEFORE_HISTORY_LABEL = "来源不详（开始留痕之前）"
_AUTOSAVE = "history-autosave.jsonl"
_SUGGESTION_KINDS = ("suggestion", "suggestion_import")
_SYNTHETIC_TARGETS = ("original", "prehistory")
_EARLIEST = datetime.min.replace(tzinfo=timezone.utc)


class BatchText(Enum):
    NEW = auto()


NEW = BatchText.NEW


@dataclass(frozen=True)
class VersionEntry:
    number: int
    text: str | None
    writer: str
    record_id: str | None = None
    previous_text: str | None = None
    batch_label: str | None = None
    reason: str | None = None
    at: str | None = None
    backfilled: bool = False
    undone: bool = False
    separator: str | None = None
    note: str | None = None
    span: str | None = None
    evidence: str | None = None


@dataclass
class Writer:
    by: str = "tool"
    tool: str | None = None
    author: str | None = None
    batch: str | None = None
    batch_label: str | None = None
    changeset_sha: str | None = None
    reasons: Mapping[str, str] | None = None
    confidences: Mapping[str, Any] | None = None
    changes: Mapping[str, str] | None = None
    device: str | None = None
    approved_by: str | None = None
    adopted_suggestions: Mapping[str, str] | None = None
    reason: str | None = None
    reuse_batch: bool = True
    batch_record: dict | None = field(default=None, init=False)

    def batch_for(self, at: str) -> dict | None:
        if self.batch_record is None and (self.batch or self.batch_label):
            self.batch_record = _record("batch", at, label=self.batch_label or self.batch, by=self.by,
                                        author=self.author, tool=self.tool, changeset_sha=self.changeset_sha)
        return self.batch_record


DEFAULT_WRITER = Writer(tool="未声明")


def text_stamp(member: object) -> dict:
    stamp = member.extra.get("text_src") if isinstance(member, Member) else None
    return stamp if isinstance(stamp, dict) else {}


def history_writer(record: dict) -> str:
    if record.get("undo_of"):
        return "撤销"
    if record.get("redo_of"):
        return "重做"
    by = record.get("by")
    if by == "manual":
        return "手改（平板）" if record.get("device") == "tablet" else "手改"
    if by == "tool":
        if record.get("attributed"):
            label = "对上清单" if record.get("evidence") == "list_text" else "按批次归属"
            if record.get("scope") == "interval":
                label += "（整段）"
            return f"工具：{record.get('tool') or '未声明'} · {label}"
        return record.get("author") or f"工具：{record.get('tool') or '未声明'}"
    return "还原" if by == "restore" else "来源不详"


def manual_overwrite_warning(stamp: dict, history: TextHistory | None) -> str:
    when = ""
    record_id = stamp.get("v")
    if history is not None and isinstance(record_id, str):
        record = history.record(record_id)
        at = record.get("at") if record is not None else None
        if isinstance(at, str):
            try:
                when = f"（{datetime.fromisoformat(at):%m-%d %H:%M}）"
            except ValueError:
                # Older or incomplete history can lack a usable time.
                pass
    return f"这一行现在是你手改的文字{when}，写入会覆盖它"


def writer_for_text(writer: Writer, scoped: Mapping[str, tuple[Writer, str | None]],
                    member_id: str, text: str | None) -> Writer:
    declared, scoped_text = scoped.get(member_id, (writer, None))
    return declared if scoped_text == text else writer


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _record_time(record: dict) -> datetime:
    at = record.get("at")
    if isinstance(at, str):
        try:
            value = datetime.fromisoformat(at)
        except ValueError:
            return _EARLIEST
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return _EARLIEST


def _version_note(record: dict, original: str | None) -> str | None:
    before, after = record.get("before"), record.get("after")
    if before is None or before == after:
        return None
    text_runs = [run for run in record.get("runs") or () if run.get("kind", "text") == "text"]
    if not text_runs or any(not run.get("src") or run.get("ins") is not None for run in text_runs):
        return None
    note = "没有改字：这一步改的是这一行包含哪几句原文（分组、拼接或挪行）"
    return note + "；和原字幕相同" if after == original else note


def _backup_spans(backups: list[str]) -> dict[str, str]:
    # The backfill block stores the snapshots in the order they were compared.
    parsed = [parse_backfill_backup_name(name) for name in backups]
    spans = {}
    if parsed and parsed[0] is not None:
        spans[""] = f"最早的备份（{parsed[0][0]:%m-%d %H:%M}）之前"
    for name, start, end in zip(backups, parsed, [*parsed[1:], None]):
        if start is None:
            continue
        at, label = start
        if end is not None:
            until, next_label = end
            end_time = until.strftime("%H:%M" if at.date() == until.date() else "%m-%d %H:%M")
            spans[name] = f"在「{label}」和「{next_label}」两个备份之间（{at:%m-%d %H:%M}–{end_time}）"
        elif name == backups[-1]:
            spans[name] = f"在「{label}」这个备份之后（{at:%m-%d %H:%M} 起）"
    return spans


def _record(kind: str, at: str, **fields) -> dict:
    return {"type": kind, "id": new_id("b_" if kind == "batch" else "h_"), "at": at, **fields}


def _events(member: Member | Comment, *, render_only: bool = False) -> set[tuple[str, int]]:
    result = {(r.render_src, r.render_e) for r in member.runs if r.render_src is not None and r.render_e is not None}
    if not render_only:
        result.update((r.src, r.e) for r in member.runs if r.src is not None and r.e is not None)
    return result


def _identities(member: Member):
    for run in member.runs:
        if run.kind == "text" and (run.src is not None or run.ins is not None):
            for offset in range(len(run.text)):
                yield run.identity(offset)


def _text_record(episode: str, at: str, op: str, before: Member | None, after: Member | None,
                 before_text: str | None, after_text: str, writer: Writer, **fields) -> dict:
    member = after if after is not None else before
    mid = member.id
    return _record(
        "text", at, episode=episode, group=member.group, member=mid, lane=member.lane,
        by=writer.by, tool=writer.tool, author=writer.author, device=writer.device, approved_by=writer.approved_by,
        reason=(writer.reasons or {}).get(mid, writer.reason), confidence=(writer.confidences or {}).get(mid),
        change=(writer.changes or {}).get(mid), op=op, before=before_text, after=after_text,
        runs=[run_to_json(r) for r in after.runs] if after is not None else None,
        src_events=[list(event) for event in sorted(_events(member))], **fields,
    )


def _lineage(pre: dict[str, Member], changes: list[tuple]) -> dict[str, list[str]]:
    if not pre or not any(after is not None and (before is None or len(pre) > 1)
                          for _, before, after, _, _ in changes):
        return {}
    owners, texts, events = defaultdict(set), defaultdict(set), defaultdict(set)
    has_new = any(before is None and after is not None for _, before, after, _, _ in changes)
    for mid, member in pre.items():
        for ident in _identities(member):
            owners[ident].add(mid)
        if has_new:
            texts[current_text(member)].add(mid)
            for event in _events(member):
                events[event].add(mid)
    result = {}
    for mid, before, after, _, visible in changes:
        if after is None:
            continue
        parents = {parent for ident in _identities(after) for parent in owners.get(ident, ()) if parent != mid}
        if not parents and before is None:
            parents = texts.get(visible) or {parent for event in _events(after, render_only=True)
                                             for parent in events.get(event, ())}
        result[mid] = sorted(parents)
    return result


def _hashes(doc: Document) -> dict[str, str]:
    return {mid: text_hash(current_text(member)) for mid, member in doc.members.items()}


def _json_lines(records: Iterable[dict]) -> bytes:
    return "".join(json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
                   for record in records).encode("utf-8")


def _read_lines(path: Path, raw: bytes) -> tuple[list[dict], int]:
    """Return the records and the byte offset after the last usable line."""
    records, end = [], 0
    lines = raw.splitlines(keepends=True)
    for i, line in enumerate(lines, 1):
        try:
            record = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if i != len(lines) or line.endswith(b"\n"):
                raise ValueError(f"{path.name} 第 {i} 行损坏") from exc
            warnings.warn(f"{path.name} 第 {i} 行不完整，已忽略", RuntimeWarning, stacklevel=2)
            break
        if not isinstance(record, dict):
            raise ValueError(f"{path.name} 第 {i} 行应为 JSON 对象")
        records.append(record)
        end += len(line)
    return records, end


class TextHistory:
    """Append-only history for one episode. The project lock serializes writers."""

    def __init__(self, episode_dir: Path, episode_id: str) -> None:
        self.path = Path(episode_dir) / "history.jsonl"
        self.episode_id = episode_id
        self.pending: list[dict] = []
        self._records: list[dict] = []
        self._by_id: dict[str, dict] = {}
        self._attributions: dict[str, dict] = {}
        self._backfill_intervals: dict[tuple[str, str], int] = {}
        self._block_spans: dict[str, str] = {}
        self._version_spans: dict[int, str] = {}
        self._attributed_batch_start: dict[str, tuple[bool, datetime, bool, int]] = {}
        self._disk_order: dict[str, int] = {}
        self._suggestions_by_target: dict[str, list[dict]] = defaultdict(list)
        self._synthetic_suggestions: dict[tuple[str, str], list[dict]] = defaultdict(list)
        self._adopted_suggestions: dict[str, set[str]] = defaultdict(set)
        self._open_suggestions: dict[str, tuple[int, str, bool]] = {}
        self._suggestion_stones: dict[str, list] = {}
        self._suggestion_stones_doc: Document | None = None
        self._suggestion_stones_revision = -1
        self._doc: Document | None = None
        self._by_member: dict[str, list[tuple[int, dict]]] = {}
        self._by_event: dict[tuple[str, int], list[tuple[int, dict]]] = defaultdict(list)
        self._by_text: dict[tuple[str, str], tuple[int, dict]] = {}
        self._latest_backfill: dict[str, tuple[int, dict]] = {}
        self._undone_ids: set[str] = set()
        self._manual_position: dict[str, int] = {}
        self._overwrite_position: dict[str, int] = {}
        self._acks: set[tuple[str, str]] = set()
        self._batch_entries: dict[str, tuple[int, dict]] = {}
        self._split_parents: set[tuple[str, str]] = set()
        self._remerge_position = -1
        self._remerge_birth: dict[str, int] = {}
        self._tx_start: dict[str, int] = {}
        self._position = 0
        self._baseline: dict[str, str] = {}
        self._initial_baseline: dict[str, str] = {}
        self._baseline_position = -1
        self._unknown: dict[str, dict] = {}
        self._header_written = False
        self._version_history_written = False
        self._loaded = False
        self._disk_end = self._valid_end = 0
        self._needs_newline = False
        self._editor: Editor | None = None

    @property
    def has_unflushed(self) -> bool:
        return bool(self.pending or self._unknown)

    @property
    def records(self) -> tuple[dict, ...]:
        return (*self._records, *self.pending)

    def load(self, doc: Document, *, baseline_doc: Document | None = None) -> None:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            raw = b""
        records, valid_end = _read_lines(self.path, raw)
        header = {"format": FORMAT, "format_version": FORMAT_VERSION, "episode": self.episode_id}
        if records and any(records[0].get(key) != value for key, value in header.items()):
            raise ValueError(f"{self.path.name} 文件头与当前集或格式不符")

        self.pending.clear()
        self._by_id.clear()
        self._attributions.clear()
        self._backfill_intervals.clear()
        self._block_spans.clear()
        self._version_spans.clear()
        self._attributed_batch_start.clear()
        self._suggestions_by_target.clear()
        self._synthetic_suggestions.clear()
        self._adopted_suggestions.clear()
        self._open_suggestions.clear()
        self._by_member.clear()
        self._by_event.clear()
        self._by_text.clear()
        self._latest_backfill.clear()
        self._undone_ids.clear()
        self._manual_position.clear()
        self._overwrite_position.clear()
        self._acks.clear()
        self._batch_entries.clear()
        self._split_parents.clear()
        self._remerge_position = -1
        self._remerge_birth.clear()
        self._tx_start.clear()
        self._position = 0
        self._baseline_position = -1
        self._baseline = {}
        self._unknown.clear()
        self._header_written = bool(records)
        self._disk_end, self._valid_end = len(raw), valid_end
        self._needs_newline = bool(valid_end and raw[valid_end - 1:valid_end] != b"\n")
        self._records = records[1:]
        self._disk_order = {record["id"]: pos for pos, record in enumerate(self._records) if "id" in record}
        self._version_history_written = self._header_written and (
            not self._records or any(record.get("type") not in _SUGGESTION_KINDS for record in self._records)
        )
        for record in self._records:
            self._index(record)
        if self._baseline_position == -1:
            self._baseline = _hashes(doc if baseline_doc is None else baseline_doc)
        self._initial_baseline = self._baseline
        self._loaded = True
        self.reconcile(doc)

    def attach(self, editor: Editor) -> None:
        if editor.history.recorder is self:
            return
        if not self._loaded:
            self.load(editor.doc)
        if editor.history.recorder is not None:
            editor.history.recorder.detach()
        self.detach()
        self._editor = editor
        editor.history.recorder = self
        editor.history.listeners.insert(0, self._on_step)

    def detach(self) -> None:
        if self._editor is not None:
            history = self._editor.history
            history.listeners.remove(self._on_step)
            history.recorder = None
            self._editor = None

    def _index(self, record: dict) -> None:
        pos = self._position
        self._position += 1
        if record.get("id") is not None:
            self._by_id[record["id"]] = record
        kind = record.get("type")
        mid, record_id = record.get("member"), record.get("id")
        if kind in ("text", "unknown") and mid is not None:
            self._index_text(pos, record, mid)
        elif kind in ("batch", "backfill") and record_id is not None:
            self._batch_entries[record_id] = pos, record
            if kind == "backfill":
                self._block_spans = _backup_spans(record.get("backups") or [])
        elif kind == "attribution":
            target = self.record(record["target"])
            if target is not None and target.get("type") == "text" and target.get("backfilled"):
                self._attributions[record["target"]] = record
                start = self._backfill_order(target)
                batch = record["batch"]
                self._attributed_batch_start[batch] = min(start, self._attributed_batch_start.get(batch, start))
        elif kind == "suggestion":
            target = record["target"]
            if target in _SYNTHETIC_TARGETS:
                self._synthetic_suggestions[mid, target].append(record)
            else:
                self._suggestions_by_target[target].append(record)
            self._open_suggestions.clear()
        elif kind == "ack":
            self._acks.add((mid, record.get("of")))
        elif kind in ("baseline", "remerge"):
            members = record.get("members") or {}
            if kind == "remerge":
                self._open_suggestions.clear()
                self._remerge_position = pos
                for mid in members.keys() - self._baseline.keys() - self._by_member.keys():
                    self._remerge_birth.setdefault(mid, pos)
            self._baseline = members
            self._baseline_position = pos

    def _index_text(self, pos: int, record: dict, mid: str) -> None:
        self._by_member.setdefault(mid, []).append((pos, record))
        self._open_suggestions.clear()
        if record.get("type") == "text" and isinstance(record.get("adopted_suggestion"), str):
            self._adopted_suggestions[record["adopted_suggestion"]].add(record["id"])
        tx = record.get("tx")
        if tx is not None:
            self._tx_start.setdefault(tx, pos)
            if record.get("op") == "拆分":
                self._split_parents.update((tx, parent) for parent in record.get("from") or ())
        if record.get("type") == "text":
            for sid, event in record.get("src_events") or ():
                self._by_event[sid, event].append((pos, record))
        if record.get("backfilled"):
            span = self._block_spans.get(record.get("backup"))
            if span is not None:
                self._version_spans[pos] = span
            self._backfill_intervals.setdefault((record.get("backup", ""), record.get("at")), pos)
            previous = self._latest_backfill.get(mid)
            if previous is None or self._batch_order(*previous) < self._batch_order(pos, record):
                self._latest_backfill[mid] = pos, record
            return
        undo_of, redo_of = record.get("undo_of") or (), record.get("redo_of") or ()
        if undo_of or redo_of:
            self._undone_ids.update(undo_of)
            self._undone_ids.difference_update(redo_of)
            for record_id in (*undo_of, *redo_of):
                original = self.record(record_id)
                if original is not None and original.get("member") == mid and isinstance(original.get("after"), str):
                    self._refresh_text_lookup(mid, original["after"])
            return
        by, after = record.get("by"), record.get("after")
        if by in WRITERS and isinstance(after, str):
            self._by_text[mid, after] = pos, record
        if by == "manual":
            self._manual_position[mid] = pos
        if by == "tool" and record.get("overwrote_manual") and record.get("id") is not None:
            self._overwrite_position[record["id"]] = pos

    def _refresh_text_lookup(self, mid: str, visible: str) -> None:
        # An undone write may have the same text as the unstamped baseline or an earlier write.
        key = mid, visible
        self._by_text.pop(key, None)
        for pos, record in reversed(self._by_member[mid]):
            if pos <= self._baseline_position:
                break
            if (not record.get("backfilled") and record.get("after") == visible and record.get("by") in WRITERS
                    and record.get("id") not in self._undone_ids
                    and not (record.get("undo_of") or record.get("redo_of"))):
                self._by_text[key] = pos, record
                break

    def add_pending(self, records: Iterable[dict]) -> None:
        """Queue records, including recovered autosave records whose IDs are not already present."""
        for record in records:
            if record.get("id") not in self._by_id:
                self._index(record)
                self.pending.append(record)
                if record.get("type") in ("text", "unknown"):
                    self._unknown.pop(record.get("member"), None)

    def capture(self, tx: Transaction, writer: Writer,
                scoped: Mapping[str, tuple[Writer, str | None]]) -> list[str]:
        pre = {mid: member for mid, member in tx.pre_members.items() if isinstance(member, Member)}
        changes = []
        for mid in tx.pre_members:
            before, after = pre.get(mid), tx.doc.members.get(mid)
            old = current_text(before) if before is not None else None
            new = current_text(after) if after is not None else ""
            if (old or "") != new:
                changes.append((mid, before, after, old, new))
            elif after is not None:
                # Snapshot restores and copies may carry a stamp for a different history.
                if before is None or "text_src" not in before.extra:
                    after.extra.pop("text_src", None)
                elif "text_src" not in after.extra or after.extra["text_src"] != before.extra["text_src"]:
                    after.extra["text_src"] = deepcopy(before.extra["text_src"])
        if not changes:
            return []
        manual_overwrites = []
        lineage = _lineage(pre, changes)
        at = _now()
        for mid, before, after, old, new in changes:
            active = writer_for_text(writer, scoped, mid, new if after is not None else None)
            batch = active.batch_for(at)
            if batch is not None and batch["id"] not in tx.text_batches:
                # Approving a changeset entry by entry is still one batch: reuse the episode's earlier record.
                same = self._same_batch(batch) if active.reuse_batch else self.record(batch["id"])
                if same is not None:
                    active.batch_record = batch = same
                else:
                    tx.text_batches[batch["id"]] = batch
            record = _text_record(self.episode_id, at, tx.label, before, after, old, new, active,
                                  tx=tx.op, batch=batch["id"] if batch else None, overwrote_manual=None,
                                  **{"from": lineage.get(mid, [])})
            suggestion_id = (active.adopted_suggestions or {}).get(mid)
            if suggestion_id is not None:
                record["adopted_suggestion"] = suggestion_id
            if active.by != "manual":
                stamp = text_stamp(before)
                if stamp.get("by") == "manual":
                    manual_overwrites.append(mid)
                    record["overwrote_manual"] = stamp.get("v")
            if after is not None:
                after.extra["text_src"] = {"by": active.by, "v": record["id"]}
            tx.text_records.append(record)
        return manual_overwrites

    def _on_step(self, tx: Transaction, how: str) -> None:
        if not tx.text_records:
            return
        self.add_pending(self._unknown[mid] for mid in tx.pre_members if mid in self._unknown)
        if how == "do":
            self.add_pending(tx.text_batches.values())
            self.add_pending(tx.text_records)
            return
        undo = how == "undo"
        prev, dest = (tx.post["members"], tx.pre_members) if undo else (tx.pre_members, tx.post["members"])
        writer, at = Writer(by="manual", tool="DuoSub"), _now()
        label = ("撤销：" if undo else "重做：") + tx.label
        link = "undo_of" if undo else "redo_of"
        for original in tx.text_records:
            mid = original["member"]
            before = prev[mid] if isinstance(prev[mid], Member) else None
            after = dest[mid] if isinstance(dest[mid], Member) else None
            record = _text_record(self.episode_id, at, label, before, after,
                                  current_text(before) if before is not None else None,
                                  current_text(after) if after is not None else "", writer,
                                  tx=tx.op, **{link: [original["id"]], "from": []})
            self.add_pending([record])

    def _append(self, records: list[dict]) -> None:
        prefix, initial = [], []
        if not self._header_written:
            prefix.append({"format": FORMAT, "format_version": FORMAT_VERSION, "episode": self.episode_id})
        writes_versions = any(record.get("type") not in _SUGGESTION_KINDS for record in records)
        if ((writes_versions and not self._version_history_written)
                or (self._version_history_written and not self._records)):
            # Suggestion-only files do not establish a baseline. A pending remerge may already be indexed.
            initial.append(_record("baseline", _now(), members=self._initial_baseline))
        data = (b"\n" if self._needs_newline else b"") + _json_lines([*prefix, *initial, *records])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a+b", buffering=0) as stream:
            if stream.seek(0, os.SEEK_END) != self._disk_end:
                raise OSError(f"{self.path.name} 已被其他写入方修改，请重新载入")
            start = self._valid_end
            if start != self._disk_end:
                stream.truncate(start)  # Remove only the damaged tail already reported by load().
                self._disk_end = start
            try:
                if stream.write(data) != len(data):
                    raise OSError(f"{self.path.name} 写入不完整")
                stream.flush()
                os.fsync(stream.fileno())
            except OSError:
                stream.truncate(start)
                raise
        self._disk_end = self._valid_end = start + len(data)
        self._needs_newline = False
        self._header_written = True
        self._version_history_written |= writes_versions
        self._by_id.update((record["id"], record) for record in initial)
        for pos, record in enumerate((*initial, *records), len(self._records)):
            if "id" in record:
                self._disk_order[record["id"]] = pos
        self._records.extend(initial)
        self._records.extend(records)

    def flush(self, *, step_records: Iterable[dict] = ()) -> None:
        """Write pending observations and any step records needed by a durable edit."""
        self.add_pending(list(self._unknown.values()))
        step_records = list(step_records)
        if self.pending or step_records:
            self._append([*self.pending, *step_records])
            # A failed append must not publish the staged step to the live recorder.
            self.add_pending(step_records)
            self.pending.clear()

    def append_backfill(self, records: list[dict], doc: Document) -> None:
        """Persist and index recovered history independently of pending live edits."""
        self.append_block(records)
        self.reconcile(doc)

    def append_block(self, records: list[dict]) -> None:
        """Persist a block independently of unsaved edits."""
        self._append(records)
        for record in records:
            self._index(record)

    def add_suggestions(self, records: list[dict], doc: Document) -> bool:
        """Persist suggestions to saved versions, or queue the entire block with its unsaved targets."""
        if not self._loaded:
            self.load(doc)
        if not records:
            return True
        if all(record["target"] in _SYNTHETIC_TARGETS or record["target"] in self._disk_order
               for record in records if record["type"] == "suggestion"):
            self.append_block(records)
            return True
        self.add_pending(records)
        self.write_autosave(self.path.parent / "journal")
        return False

    def write_autosave(self, journal_dir: Path) -> None:
        path = Path(journal_dir) / _AUTOSAVE
        if not self.pending:
            path.unlink(missing_ok=True)
            return
        data = _json_lines(self.pending)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=path.name + ".", suffix=".tmp", dir=path.parent,
                                         delete=False) as stream:
            tmp = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            except OSError:
                stream.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    @staticmethod
    def load_autosave(journal_dir: Path) -> list[dict]:
        path = Path(journal_dir) / _AUTOSAVE
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return []
        return _read_lines(path, raw)[0]

    @staticmethod
    def discard_autosave(journal_dir: Path, stamp: str) -> None:
        path = Path(journal_dir) / _AUTOSAVE
        if path.exists():
            path.replace(path.with_name(f"history-autosave-discarded-{stamp}.jsonl"))

    def _matches_stamp(self, member: Member, visible: str) -> dict | None:
        stamp = member.extra.get("text_src")
        record = self._by_id.get(stamp.get("v")) if isinstance(stamp, dict) else None
        if (record is not None and record.get("type") in ("text", "unknown") and record.get("member") == member.id
                and record.get("after") == visible and record.get("by") == stamp.get("by")):
            return record
        return None

    def _latest_live_record(self, mid: str) -> dict | None:
        for pos, record in reversed(self._by_member.get(mid, ())):
            if pos <= self._baseline_position:
                break
            if not record.get("backfilled"):
                return record
        return None

    def _matching_backfill(self, mid: str, visible: str) -> dict | None:
        entry = self._latest_backfill.get(mid)
        if entry is not None and entry[1].get("after") == visible:
            return entry[1]
        return None

    def reconcile(self, doc: Document) -> dict[str, str]:
        self._doc = doc
        self._open_suggestions.clear()
        self._suggestion_stones.clear()
        self._suggestion_stones_doc = None
        unknown = {}
        if self.has_version_history:
            at = _now()
            for mid, member in doc.members.items():
                visible = current_text(member)
                latest = self._latest_live_record(mid)
                explained = latest.get("after") == visible if latest is not None else (
                    self._baseline.get(mid) == text_hash(visible) or self._matching_backfill(mid, visible) is not None)
                # Saving writes the log first. A surviving, valid stamp can point to the earlier committed text.
                if not explained and not self._matches_stamp(member, visible):
                    unknown[mid] = _text_record(self.episode_id, at, "来源不详", None, member, None, visible,
                                               Writer(by="unknown"), **{"from": []})
        self._unknown = unknown
        return {mid: "来源不详" for mid in unknown}

    def record(self, record_id: str) -> dict | None:
        return self._by_id.get(record_id)

    def effective_record(self, record: dict) -> dict:
        """Return the writer view of a record while keeping the stored record intact."""
        attribution = self._attributions.get(record.get("id"))
        if attribution is None:
            return record
        fields = ("by", "tool", "author", "batch", "reason", "scope", "evidence")
        return {**record, **{key: attribution.get(key) for key in fields}, "attributed": True}

    def versions(self, member_id: str) -> list[dict]:
        """Own versions and inherited versions strictly before their point of divergence."""
        found = self._version_records([(member_id, self._position)])
        return [found[pos] for pos in sorted(found, key=lambda pos: self._batch_order(pos, found[pos]))]

    def _version_records(self, stack: list[tuple[str, int]]) -> dict[int, dict]:
        found, visited = {}, {}
        while stack:
            mid, cutoff = stack.pop()
            if visited.get(mid, -1) >= cutoff:
                continue
            visited[mid] = cutoff
            for pos, record in self._by_member.get(mid, ()):
                if pos >= cutoff and not record.get("backfilled"):
                    continue
                found[pos] = record
                start = self._tx_start.get(record.get("tx"), pos)
                stack.extend((parent, start) for parent in (record.get("from") or ()))
        return found

    def _version_lineage(self, member: Member, doc: Document | None, stones, hidden) -> dict[int, dict]:
        stack = [(member.id, self._position)]
        if self._remerge_position >= 0 and doc is not None:
            # A remerge creates fresh member IDs. Reattach older versions by source event.
            events = _events(member)
            events.update((stone.src, stone.e) for stone in stones)
            for comment in hidden:
                events.update(_events(comment))
            for event in events:
                for pos, record in self._by_event.get(event, ()):
                    if pos < self._remerge_position or record.get("backfilled"):
                        stack.append((record["member"], min(pos + 1, self._remerge_position)))
        return self._version_records(stack)

    def version_list(self, member: Member, doc: Document, sources: Mapping, *,
                     include_prehistory: bool = False) -> list[VersionEntry]:
        stones = [stone for stone in doc.tombstones if stone.member == member.id]
        hidden = text_origin.hidden_pieces(doc, member)
        original, _ = text_origin.original_text(member, sources, stones, hidden)
        entries = [VersionEntry(number=0, text=original, writer="原字幕")]
        found = self._version_lineage(member, doc, stones, hidden)
        records = sorted(((pos, record) for pos, record in found.items() if record.get("type") == "text"),
                         key=lambda item: self._batch_order(*item))
        if include_prehistory:
            before = records[0][1].get("before") if records else None
            if before is None and self.mark_state(member) == "before_history":
                before = current_text(member)
            if before is not None and before != original:
                writer = "最早的备份里" if records and records[0][1].get("backfilled") else BEFORE_HISTORY_LABEL
                entries.append(VersionEntry(1, before, writer, previous_text=original))
        undone = set()
        for _, record in records:
            undone.update(record.get("undo_of") or ())
            undone.difference_update(record.get("redo_of") or ())
        remerge_separator = True
        for pos, record in records:
            separator = self._lineage_separator(record, pos, doc)
            if remerge_separator and self._remerge_position >= 0 and (
                    pos < self._remerge_position or record.get("backfilled")):
                separator = "整集重新合并之前"
                remerge_separator = False
            record = self.effective_record(record)
            batch = self._batch_entries.get(record.get("batch"))
            entries.append(VersionEntry(
                number=len(entries), record_id=record.get("id"), text=record.get("after"),
                previous_text=entries[-1].text, writer=history_writer(record),
                batch_label=batch[1].get("label") if batch else None, reason=record.get("reason"),
                at=record.get("at"), backfilled=bool(record.get("backfilled")),
                undone=record.get("id") in undone, separator=separator,
                note=_version_note(record, original), span=self._version_spans.get(pos),
                evidence=record.get("evidence"),
            ))
        return entries

    @property
    def has_suggestions(self) -> bool:
        return bool(self._suggestions_by_target or self._synthetic_suggestions)

    def suggestions_for(self, member: Member, entries: Iterable[VersionEntry]) -> dict[int, list[dict]]:
        """Group suggestions under the versions they target, in physical file order."""
        result = {}
        for index, entry in enumerate(entries):
            if entry.record_id is not None:
                records = self._suggestions_by_target.get(entry.record_id)
            else:
                target = "original" if entry.number == 0 else "prehistory"
                records = self._synthetic_suggestions.get((member.id, target))
            if records:
                # Unflushed records follow all records on disk, even independent appends.
                result[index] = sorted(records, key=lambda record: self._disk_order.get(record["id"], len(self._records)))
        return result

    def _suggestion_state(self, suggestion: dict, visible: str) -> str:
        adoptions = self._adopted_suggestions.get(suggestion["id"])
        if adoptions and not adoptions.issubset(self._undone_ids):
            return "adopted"
        return "closed" if suggestion["verdict"] == "rewritten" or suggestion["text"] == visible else "open"

    def suggestion_state(self, suggestion: dict, member: Member) -> str:
        return self._suggestion_state(suggestion, current_text(member))

    def has_open_suggestions(self, member: Member) -> bool:
        if not self.has_suggestions:
            return False
        doc = self._editor.doc if self._editor is not None else self._doc
        revision = doc.revision if doc is not None else 0
        visible = current_text(member)
        cached = self._open_suggestions.get(member.id)
        if cached is not None and cached[:2] == (revision, visible):
            return cached[2]
        records = [record for target in _SYNTHETIC_TARGETS
                   for record in self._synthetic_suggestions.get((member.id, target), ())]
        if self._suggestions_by_target:
            stones, hidden = (), ()
            if self._remerge_position >= 0 and doc is not None:
                if self._suggestion_stones_doc is not doc or self._suggestion_stones_revision != revision:
                    by_member = defaultdict(list)
                    for stone in doc.tombstones:
                        by_member[stone.member].append(stone)
                    self._suggestion_stones = by_member
                    self._suggestion_stones_doc = doc
                    self._suggestion_stones_revision = revision
                    self._open_suggestions.clear()
                stones = self._suggestion_stones.get(member.id, ())
                hidden = text_origin.hidden_pieces(doc, member)
            for record in self._version_lineage(member, doc, stones, hidden).values():
                if record.get("type") == "text":
                    records.extend(self._suggestions_by_target.get(record.get("id"), ()))
        opened = any(self._suggestion_state(record, visible) == "open" for record in records)
        self._open_suggestions[member.id] = revision, visible, opened
        return opened

    def _lineage_separator(self, record: dict, pos: int, doc: Document) -> str | None:
        parents = record.get("from") or ()
        op, tx = record.get("op"), record.get("tx")
        if op == "拆分" and (parents or (tx, record.get("member")) in self._split_parents):
            return "在这里拆成两行"
        if len(parents) >= 2 or (parents and op == "合并"):
            # The surviving member is implicit in 'from' for the normal two-line merge.
            return "和下一行合并"
        if not parents or op != "移动分界":
            return None
        donor = doc.members.get(parents[0])
        if donor is not None:
            gid = donor.group
        else:
            # Moving all text can remove the donor while leaving its group in the document.
            gid = next((prior.get("group") for prior_pos, prior in reversed(self._by_member.get(parents[0], ()))
                        if prior_pos < pos or (tx is not None and prior.get("tx") == tx)), None)
        try:
            return f"从第 {doc.group_index(gid) + 1} 行移入"
        except KeyError:
            return "从别的行移入"

    def _explaining_record(self, member: Member, visible: str) -> dict | None:
        stamped = self._matches_stamp(member, visible)
        if stamped is not None:
            latest = self._latest_live_record(member.id)
            # Unknown observations may supersede an older stamp without editing it.
            if latest is not None and latest.get("by") == "unknown" and latest.get("after") == visible:
                return latest
            return self.effective_record(stamped)
        pos, record = self._by_text.get((member.id, visible), (-1, None))
        if pos <= self._baseline_position:
            record = self._matching_backfill(member.id, visible)
        return self.effective_record(record) if record is not None else None

    def state(self, member: Member) -> str | None:
        if member.id in self._unknown:
            return "unknown"
        record = self._explaining_record(member, current_text(member))
        return record["by"] if record is not None else None

    def explaining_record(self, member: Member) -> dict | None:
        """Return the record currently explaining the member's text, if one is known."""
        if member.id in self._unknown:
            return None
        return self._explaining_record(member, current_text(member))

    def _unacknowledged_overwrite(self, mid: str, record: dict) -> str | None:
        record_id = record.get("id")
        pos = self._overwrite_position.get(record_id)
        # An ack can be persisted ahead of pending text records. Its ID reference is causal.
        if pos is not None and (mid, record_id) not in self._acks and self._manual_position.get(mid, -1) < pos:
            return record["overwrote_manual"]
        return None

    def mark_state(self, member: Member) -> str | None:
        """Writer colour for the current text. Callers use text_origin to decide whether to show a mark."""
        if member.id in self._unknown:
            return "unknown"
        visible = current_text(member)
        record = self._explaining_record(member, visible)
        if record is not None:
            return "manual_overwritten" if self._unacknowledged_overwrite(member.id, record) else record["by"]
        baseline = self._baseline.get(member.id)
        if self.has_version_history and baseline is not None and baseline == text_hash(visible):
            return "before_history"
        return None

    def overwritten_record(self, member: Member) -> dict | None:
        """Return the unresolved tool and manual records. An unavailable manual record is represented by None."""
        if member.id in self._unknown:
            return None
        tool = self._explaining_record(member, current_text(member))
        manual_id = self._unacknowledged_overwrite(member.id, tool) if tool is not None else None
        return {"tool": tool, "manual": self.record(manual_id)} if manual_id else None

    @property
    def has_history_file(self) -> bool:
        return self._header_written

    @property
    def has_version_history(self) -> bool:
        """Whether a save or backfill has established the history of text versions."""
        return self._version_history_written

    @property
    def has_records(self) -> bool:
        """Whether there is version history to show, including this session's unsaved edits."""
        return self.has_version_history or any(record.get("type") not in _SUGGESTION_KINDS for record in self.pending)

    def batch_of(self, member: Member) -> str | None:
        record = self.explaining_record(member)
        return record.get("batch") if record is not None else None

    _BATCH_KEY = ("label", "by", "author", "tool", "changeset_sha")

    def _same_batch(self, batch: dict) -> dict | None:
        key = tuple(batch.get(name) for name in self._BATCH_KEY)
        for _, record in self._batch_entries.values():
            if (record.get("type") == "batch" and not record.get("backfilled")
                    and tuple(record.get(name) for name in self._BATCH_KEY) == key):
                return record
        return None

    def batches(self) -> list[dict]:
        """Batches to choose from (newest first). A backfill block only groups recovered records: not a batch."""
        ordered = sorted(self._batch_entries.values(), key=lambda item: (_record_time(item[1]), item[0]), reverse=True)
        return [record for _, record in ordered if record.get("type") == "batch"]

    def _batch_order(self, pos: int, record: dict) -> tuple[bool, datetime, bool, int]:
        # Backfills are appended on disk but precede live records in the comparison timeline.
        batch = self._batch_entries.get(record.get("batch"))
        backfill = record.get("type") == "backfill" or record.get("backfilled") or (
            batch is not None and batch[1].get("type") == "backfill")
        # The oldest interval and the first backup interval share a timestamp.
        before_oldest = record.get("backup") == ""
        return not backfill, _record_time(record) if backfill else _EARLIEST, not before_oldest, pos

    def _backfill_order(self, record: dict) -> tuple[bool, datetime, bool, int]:
        # Compare at the recovered interval's start, even when the batch was appended later.
        pos = self._backfill_intervals[record.get("backup", ""), record.get("at")]
        return self._batch_order(pos, record)

    def text_before_batch(self, member: Member, batch_id: str) -> str | None | BatchText:
        """Visible text before a batch, NEW for a member absent then, or None for an unknown batch."""
        batch = self._batch_entries.get(batch_id)
        if batch is None:
            return None
        attributed_start = self._attributed_batch_start.get(batch_id)
        cutoff = self._batch_order(*batch) if attributed_start is None else attributed_start
        if member.id in self._remerge_birth and (True, _EARLIEST, True, self._remerge_birth[member.id]) >= cutoff:
            return NEW
        before, after = None, None
        for pos, record in self._by_member.get(member.id, ()):
            if record.get("type") != "text":
                continue
            record = self.effective_record(record)
            order = (self._backfill_order(record) if attributed_start is not None and record.get("backfilled")
                     else self._batch_order(pos, record))
            position = order, pos
            if order < cutoff:
                if before is None or before[0] < position:
                    before = position, record
            elif after is None or position < after[0]:
                after = position, record
        if before is not None:
            record = before[1]
            deleted = not record.get("backfilled") and "runs" in record and record["runs"] is None
            return NEW if deleted else record.get("after")
        if after is not None:
            record = after[1]
            # An unknown observation also uses before=null, even for a pre-existing member.
            if record.get("before") is None:
                # Backfilled new lines say so explicitly; other backfill records without `before` predate history.
                created = bool(record.get("created")) if record.get("backfilled") else record.get("by") != "unknown"
                if created:
                    return NEW
            return record.get("before")
        return current_text(member)

    def changed_since(self, member: Member, batch_id: str) -> str:
        before = self.text_before_batch(member, batch_id)
        if before is NEW:
            return text_origin.NEW
        if before is not None and text_origin.normalized(before) != text_origin.normalized(current_text(member)):
            return text_origin.CHANGED
        return text_origin.SAME

    def note_remerge(self, doc: Document) -> None:
        self.add_pending(list(self._unknown.values()))
        self.add_pending([_record("remerge", _now(), members=_hashes(doc))])

    def ack(self, member_id: str, record_id: str) -> None:
        record = _record("ack", _now(), member=member_id, of=record_id)
        self._append([record])
        self._index(record)
