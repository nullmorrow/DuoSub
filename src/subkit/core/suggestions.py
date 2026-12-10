"""Locate and deduplicate history-only suggestions from a UTF-8 import file."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from .text_history import VersionEntry, _record, _record_time, text_hash


VERDICT_NAMES = {"rejected": "未采纳", "rewritten": "改写后采纳", "pending": "待定"}
VERDICT_LABELS = {"rejected": "未采纳的建议", "rewritten": "建议原文（改写后采纳）", "pending": "待定的建议"}
_METADATA = ("author", "reason", "verdict_reason", "decided_by", "item", "adopted_text")
_DECISION = ("verdict", "verdict_reason", "decided_by")


@dataclass(frozen=True)
class SuggestionFile:
    path: Path
    sha256: str
    batch: str | None
    entries: list[dict]


@dataclass
class SuggestionMatch:
    episode: str
    member: str
    status: str = "unmatched"
    version: int | None = None
    reason: str | None = None
    versions: tuple[VersionEntry, ...] = ()
    record: dict | None = None

    def report(self) -> dict:
        return {name: getattr(self, name) for name in ("episode", "member", "status", "version", "reason")}


def load_suggestions(path: Path) -> SuggestionFile:
    message = f"无法识别的建议文件：{path}"
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(message) from exc
    if (not isinstance(data, dict) or data.get("format") != "duosub-suggestions"
            or type(data.get("version")) is not int or data["version"] != 1
            or not isinstance(data.get("suggestions"), list)):
        raise ValueError(message)
    defaults = {key: data.get(key) for key in ("batch", "author", "decided_by")}
    entries = [{**defaults, **entry} if isinstance(entry, dict) else {} for entry in data["suggestions"]]
    batch = defaults["batch"]
    return SuggestionFile(path.resolve(), hashlib.sha256(raw).hexdigest(),
                          batch if isinstance(batch, str) and batch.strip() else None, entries)


def episode_selector(entry: dict) -> str:
    value = entry.get("episode")
    return str(value) if isinstance(value, str) or type(value) is int else ""


def locate_version(entries: list[VersionEntry], text: str,
                   version_at: datetime | None = None) -> VersionEntry | None:
    # version_list is numbered in ascending order, including undone versions.
    return next((entry for entry in reversed(entries)
                 if entry.text == text and (version_at is None or _record_time({"at": entry.at}) <= version_at)), None)


def suggestion_record(episode: str, member, target: VersionEntry, entry: dict, at: str, *,
                      source: str, import_id: str | None = None) -> dict:
    return _record(
        "suggestion", at, episode=episode, member=member.id, group=member.group, lane=member.lane,
        target=target.record_id or ("original" if target.number == 0 else "prehistory"),
        expect_hash=text_hash(target.text), text=entry["text"], batch=entry["batch"], verdict=entry["verdict"],
        source=source, **{"import": import_id}, **{name: entry.get(name) for name in _METADATA},
    )


def _key(record: dict) -> tuple:
    digest = hashlib.sha256(record["text"].encode("utf-8")).hexdigest()
    return record["member"], record["expect_hash"], digest, record.get("author"), record["batch"]


class SuggestionMatcher:
    """Match entries for one saved episode against disk records and this file's earlier matches."""

    def __init__(self, episode) -> None:
        self.episode = episode
        self.history = episode.text_history if episode.document is not None else None
        self._seen = {}
        if self.history is not None:
            for record in self.history.records:
                if record.get("type") == "suggestion":
                    self._seen.setdefault(_key(record), record)
        self._versions: dict[str, list[VersionEntry]] = {}

    def match(self, entry: dict, at: str, import_id: str) -> SuggestionMatch:
        episode = self.episode
        mid = entry.get("member")
        mid = mid if isinstance(mid, str) else ""
        result = SuggestionMatch(episode.id, mid)
        member = episode.document.members.get(mid) if self.history is not None else None
        if member is None:
            result.reason = f"找不到成员 {mid}"
            return result
        verdict = entry.get("verdict")
        if not isinstance(verdict, str) or verdict not in VERDICT_NAMES:
            result.reason = "裁定只能是 rejected、rewritten 或 pending"
            return result
        proposed = entry.get("text")
        if not isinstance(proposed, str) or not proposed.strip():
            result.reason = "建议的文字不能为空"
            return result
        batch = entry.get("batch")
        if not isinstance(batch, str) or not batch.strip():
            result.reason = "建议必须填写批次"
            return result
        for field in _METADATA:
            if entry.get(field) is not None and not isinstance(entry[field], str):
                result.reason = f"{field} 必须是文字"
                return result
        expect = entry.get("expect")
        anchor = expect.get("text") if isinstance(expect, dict) else None
        cutoff = expect.get("version_at") if isinstance(expect, dict) else None
        if cutoff is not None:
            try:
                cutoff = datetime.fromisoformat(cutoff)
            except (TypeError, ValueError):
                result.reason = "expect.version_at 必须是 ISO 8601 时间"
                return result
            if cutoff.tzinfo is None:
                cutoff = cutoff.replace(tzinfo=timezone.utc)
        if mid not in self._versions:
            self._versions[mid] = self.history.version_list(
                member, episode.document, episode.sources, include_prehistory=True,
            )
        entries = self._versions[mid]
        target = locate_version(entries, anchor, cutoff) if isinstance(anchor, str) else None
        if target is None:
            result.reason = "这一行没有哪一版的文字等于 expect.text"
            result.versions = tuple(entries)
            return result
        if proposed == target.text:
            result.reason = "建议和它针对的那一版文字相同"
            return result

        result.version = target.number
        record = suggestion_record(episode.id, member, target, entry, at, source="file", import_id=import_id)
        key = _key(record)
        previous = self._seen.get(key)
        if previous is None:
            self._seen[key] = record
            result.status, result.record = "matched", record
        elif all(previous.get(field) == record.get(field) for field in _DECISION):
            result.status = "duplicate"
        else:
            result.status, result.reason = "conflict", "已导入过，裁定不同"
        return result
