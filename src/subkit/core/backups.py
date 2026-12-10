"""List episode backups and compare their document content without writing."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
import re

from ..ass.tags import POSITION_TAGS, parse_block
from ..ass.text import tokenize
from ..model.document import Document, Group, Member
from .convert import DIALOGUE_ROLES
from .editor_text import editing_text
from .render_origin import EFFECT_OWN, SOURCE_TAGS_OFF


BACKFILL_BACKUP_NAME = re.compile(r"document-(\d{8})(?:-(\d{6}))?-(.+)\.json")
_STAMP = r"[0-9]{8}-[0-9]{6}"
_BACKUP = re.compile(rf"document-(?P<stamp>{_STAMP})-(?P<label>.+?)(?:-(?P<suffix>[1-9][0-9]*))?\.json")
_DISCARDED = re.compile(rf"autosave-discarded-(?P<stamp>{_STAMP})(?:-(?P<suffix>[1-9][0-9]*))?\.json")

DIFF_LABELS = {
    "text": "文字", "time": "时间", "style": "样式／角色", "position": "位置", "overrides": "覆盖项",
    "effect": "特效", "hidden": "隐藏", "annotations": "读音", "other": "其他",
}
_HIDDEN_COMMENTS = {"hidden_filler", "user_hidden"}


@dataclass(frozen=True)
class Backup:
    path: Path
    name: str
    time: datetime
    label: str


@dataclass(frozen=True)
class GroupDiff:
    group: str
    row: int
    start: int
    current: str | None
    backup: str | None
    categories: tuple[str, ...] = ()


@dataclass(frozen=True)
class DocumentDiff:
    # Added and removed are relative to the backup. Row and time follow the
    # current document wherever the group still exists.
    added: list[GroupDiff]
    removed: list[GroupDiff]
    changed: list[GroupDiff]
    document_fields: tuple[str, ...]

    def category_counts(self) -> dict[str, int]:
        return {name: sum(name in row.categories for row in self.changed) for name in DIFF_LABELS}


def parse_backfill_backup_name(name: str, *, allow_date_only: bool = False) -> tuple[datetime, str] | None:
    match = BACKFILL_BACKUP_NAME.fullmatch(name)
    if match is None:
        return None
    date, time, label = match.groups()
    if time is None and not allow_date_only:
        return None
    try:
        return datetime.strptime(date + (time or "000000"), "%Y%m%d%H%M%S"), label
    except ValueError:
        return None


def list_backups(episode_dir: Path) -> list[Backup]:
    journal = Path(episode_dir) / "journal"
    found = []
    for folder, pattern in ((journal / "backups", _BACKUP), (journal, _DISCARDED)):
        for path in folder.glob("*.json"):
            match = pattern.fullmatch(path.name)
            if match is None or not path.is_file():
                continue
            try:
                stamp = datetime.strptime(match["stamp"], "%Y%m%d-%H%M%S")
            except ValueError:
                continue
            label = match.groupdict().get("label") or "放弃的自动保存"
            backup = Backup(path, path.name, stamp, label)
            found.append((stamp, label, int(match["suffix"] or 0), path.name, backup))
    found.sort(key=lambda entry: entry[:-1], reverse=True)
    return [entry[-1] for entry in found]


def same_document_content(current: Document, backup: Document) -> bool:
    """The document revision is the editor's clock, independent of the backup's."""
    return current == replace(backup, revision=current.revision)


def _position_tags(tags) -> tuple[str, ...]:
    return tuple(tag.raw for tag in tags if tag.name in POSITION_TAGS)


def _member_position(member: Member) -> tuple:
    role = member.role if member.role in DIALOGUE_ROLES else None
    explicit = {key: value for key, value in member.overrides.items() if key in POSITION_TAGS}
    raw = _position_tags(parse_block(member.overrides.get("raw") or ""))
    inline = tuple(tag for run in member.runs if run.kind == "tag" for token in tokenize(run.text)
                   if token.kind == "tags" for tag in _position_tags(token.tags))
    return role, member.margins, explicit, raw, inline


def _member_categories(current: Member, backup: Member) -> set[str]:
    if current == backup:
        return set()
    values = {
        "text": (editing_text(current), editing_text(backup)),
        "time": ((current.start, current.end, current.extra.get("time_src"), current.extra.get("time_manual")),
                 (backup.start, backup.end, backup.extra.get("time_src"), backup.extra.get("time_manual"))),
        "style": ((current.style, current.role), (backup.style, backup.role)),
        "position": (_member_position(current), _member_position(backup)),
        "overrides": ((current.overrides, current.format), (backup.overrides, backup.format)),
        "effect": ((current.effect, current.extra.get(EFFECT_OWN), current.extra.get(SOURCE_TAGS_OFF)),
                   (backup.effect, backup.extra.get(EFFECT_OWN), backup.extra.get(SOURCE_TAGS_OFF))),
    }
    return {name for name, (left, right) in values.items() if left != right} or {"other"}


def _comments(doc: Document, group: Group, *, hidden: bool) -> list:
    return [doc.comments[cid] for cid in group.comments
            if (doc.comments[cid].kind in _HIDDEN_COMMENTS) == hidden]


def _notes_by_group(doc: Document) -> dict:
    by_group = defaultdict(dict)
    for aid, annotation in doc.annotations.items():
        by_group[doc.members[annotation.member].group][aid] = annotation
    return by_group


def _snippet(doc: Document, group: Group) -> str:
    pieces = [editing_text(member) for member in doc.members_of(group)]
    if not any(pieces):
        pieces = [doc.comments[cid].content for cid in group.comments]
    text = " / ".join(pieces)
    text = " ".join(text.split())
    return text if len(text) <= 80 else text[:79] + "…"


def diff_documents(current: Document, backup: Document) -> DocumentDiff:
    current_rows = {group.id: row for row, group in enumerate(current.groups, 1)}
    backup_rows = {group.id: row for row, group in enumerate(backup.groups, 1)}
    current_notes, backup_notes = _notes_by_group(current), _notes_by_group(backup)
    fields = [name for name in ("karaoke", "tombstones", "rules", "extra")
              if getattr(current, name) != getattr(backup, name)]
    if [gid for gid in current_rows if gid in backup_rows] != [gid for gid in backup_rows if gid in current_rows]:
        fields.append("order")
    diff = DocumentDiff([], [], [], tuple(fields))

    for group in current.groups:
        row = current_rows[group.id]
        start, _ = current.group_time(group)
        if group.id not in backup_rows:
            diff.added.append(GroupDiff(group.id, row, start, _snippet(current, group), None))
            continue
        old = backup.groups[backup_rows[group.id] - 1]
        categories = set()
        if group.members != old.members or _comments(current, group, hidden=False) != _comments(backup, old, hidden=False):
            categories.add("text")
        if ("hidden" in group.flags) != ("hidden" in old.flags) or (
                _comments(current, group, hidden=True) != _comments(backup, old, hidden=True)):
            categories.add("hidden")
        if current_notes.get(group.id) != backup_notes.get(group.id):
            categories.add("annotations")
        if (group.kind, group.state, group.origin, group.extra, set(group.flags) - {"hidden"}) != (
                old.kind, old.state, old.origin, old.extra, set(old.flags) - {"hidden"}):
            categories.add("other")
        for mid in set(group.members).intersection(old.members):
            categories.update(_member_categories(current.members[mid], backup.members[mid]))
        if categories or group != old:
            names = tuple(name for name in DIFF_LABELS if name in categories) or ("other",)
            diff.changed.append(GroupDiff(group.id, row, start, _snippet(current, group), _snippet(backup, old), names))
    for group in backup.groups:
        if group.id not in current_rows:
            start, _ = backup.group_time(group)
            diff.removed.append(GroupDiff(group.id, backup_rows[group.id], start, None, _snippet(backup, group)))
    return diff
