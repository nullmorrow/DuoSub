"""Whether a line's text still is the source subtitle's (docs/TEXT-HISTORY.md §3.1).  No Qt; reads only.

The document already keeps a character ledger: every visible character is either a source character
(``Run.src``/``e``/``a``) or typed (``Run.ins``); removed source characters leave a Tombstone carrying the
member id, and edge pieces hidden by the user become ``user_hidden`` comments placed before/after the member.

A line is **changed** when both hold:

* the ledger shows an edit on it: typed text (spaces included; the separators split/merge/move add are not
  typed text), a tombstone of its own, or a piece hidden by the user; and
* its text differs from the source text attributed to it, compared in the stored form after a light
  normalisation (ASS blocks and line breaks dropped, NFKC, runs of white space as one space).

Display rules (punctuation profiles, script conversion, replacements) never take part.  A line without any
source character or copied source context is **new**.  Only dialogue and sign groups are tracked; songs,
info groups and comment members are not.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Mapping, Optional

from ..model.document import Comment, Document, Group, Member, Tombstone

SAME = "same"
CHANGED = "changed"
NEW = "new"
TRACKED_GROUP_KINDS = ("dialogue", "sign")

_ASS_BLOCK = re.compile(r"\{[^}]*\}")
_ASS_BREAK = re.compile(r"\\[Nnh]")
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class TextOrigin:
    status: str                   # SAME | CHANGED | NEW
    original: Optional[str]       # source text attributed to the line; None for a new line
    basis: str                    # "source" (its own characters) | "copy" (copied source context) | "typed"


def normalized(text: str) -> str:
    """The comparison form: no ASS blocks, line breaks as spaces, NFKC, white space runs as one space."""
    text = _ASS_BREAK.sub(" ", _ASS_BLOCK.sub("", text))
    return _SPACE.sub(" ", unicodedata.normalize("NFKC", text)).strip()


def is_tracked(doc: Document, member: Member) -> bool:
    if member.role == "comment":
        return False
    try:
        return doc.group(member.group).kind in TRACKED_GROUP_KINDS
    except KeyError:
        return False


def current_text(member: Member) -> str:
    """Visible text: every run except tags (ASS controls and DuoSub's private marks are tag runs)."""
    return "".join(r.text for r in member.runs if r.kind != "tag")


def hidden_pieces(doc: Document, member: Member) -> list[Comment]:
    """Edge pieces of this member hidden by the user (not fillers the merge hid automatically)."""
    try:
        group = doc.group(member.group)
    except KeyError:
        return []
    out = []
    for cid in group.comments:
        comment = doc.comments.get(cid)
        if comment is not None and comment.kind == "user_hidden" and member.id in (
                comment.position.get("before"), comment.position.get("after")):
            out.append(comment)
    return out


def _event_text(sources: Mapping, sid: str, e: int) -> Optional[str]:
    source = sources.get(sid)
    if source is None or e is None or not 0 <= e < len(source.events):
        return None
    return source.event(e).text


KEPT, DELETED, HIDDEN, JOIN = "kept", "deleted", "hidden", "join"


def _merge(pieces: Iterable[tuple[str, object]]) -> list[tuple[str, object]]:
    out: list[tuple[str, object]] = []
    for text, how in pieces:
        if out and out[-1][1] == how:
            out[-1] = (out[-1][0] + text, how)
        elif text:
            out.append((text, how))
    return out


def original_pieces(member: Member, sources: Mapping, stones: Iterable[Tombstone] = (),
                    hidden: Iterable[Comment] = ()) -> tuple[list[tuple[str, str]], str]:
    """The source text attributed to the member, as display pieces ``(text, how)``, and its basis ("source",
    "copy" or "typed").  ``how``: KEPT (still in the line), DELETED (a tombstone of the line), HIDDEN (a piece
    the user hid) or JOIN (a space this function adds between pieces).

    Its own source characters, its tombstones and its user-hidden pieces, in source order.  A space joins
    different source lines, and two pieces of one line whose source gap is only spaces, line breaks or ASS
    blocks.  Without any such character, a copied line's retained source context gives the whole source line
    (speaker labels and other metadata excluded) as one KEPT piece.  A new line gives no pieces."""
    chars: dict[tuple[str, int, int], tuple[str, str]] = {}
    for r in member.runs:
        if r.kind == "text" and r.src is not None:
            for k, ch in enumerate(r.text):
                chars[(r.src, r.e, r.a + k)] = (ch, KEPT)
    for stone in stones:
        for k, ch in enumerate(stone.text):
            chars.setdefault((stone.src, stone.e, stone.a + k), (ch, DELETED))
    for comment in hidden:
        for r in comment.runs:
            if r.kind == "text" and r.src is not None:
                for k, ch in enumerate(r.text):
                    chars.setdefault((r.src, r.e, r.a + k), (ch, HIDDEN))
    if chars:
        out: list[tuple[str, str]] = []
        prev: Optional[tuple[str, int, int]] = None
        for (sid, e, k), piece in sorted(chars.items()):
            if prev is not None:
                if prev[:2] != (sid, e):
                    out.append((" ", JOIN))
                elif k > prev[2] + 1:
                    gap = (_event_text(sources, sid, e) or "")[prev[2] + 1:k]
                    if not normalized(gap):
                        out.append((" ", JOIN))
            out.append(piece)
            prev = (sid, e, k)
        return _merge(out), "source"
    for r in member.runs:
        if r.render_src is None or r.render_e is None:
            continue
        text = _event_text(sources, r.render_src, r.render_e)
        if text is None:
            continue
        spans = {k for span in sources[r.render_src].spans_of(r.render_e) for k in range(span.a, span.b)}
        return _merge([("".join(ch for k, ch in enumerate(text) if k not in spans), KEPT)]), "copy"
    return [], "typed"


def original_text(member: Member, sources: Mapping, stones: Iterable[Tombstone] = (),
                  hidden: Iterable[Comment] = ()) -> tuple[Optional[str], str]:
    """The source text attributed to the member (see ``original_pieces``) and its basis; None for a new line."""
    pieces, basis = original_pieces(member, sources, stones, hidden)
    return ("".join(text for text, _how in pieces) if basis != "typed" else None), basis


def current_pieces(member: Member) -> list[tuple[str, bool]]:
    """The visible text as display pieces ``(text, typed)``: typed is True for characters typed into the line
    (not for separators that split, merge or move put in)."""
    return _merge((r.text, r.kind == "text" and r.src is None) for r in member.runs if r.kind != "tag")


def has_edit_marks(member: Member, stones: Iterable[Tombstone] = (), hidden: Iterable[Comment] = ()) -> bool:
    """The ledger shows an edit: typed text, a tombstone of its own or a piece hidden by the user."""
    typed = any(r.kind == "text" and r.src is None and r.text for r in member.runs)
    return typed or any(True for _ in stones) or any(True for _ in hidden)


def judge(member: Member, sources: Mapping, stones: Iterable[Tombstone] = (),
          hidden: Iterable[Comment] = ()) -> TextOrigin:
    stones, hidden = list(stones), list(hidden)
    original, basis = original_text(member, sources, stones, hidden)
    if original is None:
        return TextOrigin(NEW, None, basis)
    changed = has_edit_marks(member, stones, hidden) and normalized(current_text(member)) != normalized(original)
    return TextOrigin(CHANGED if changed else SAME, original, basis)


def _stone_key(stone: Tombstone) -> tuple:
    return (stone.src, stone.e, stone.a, stone.b, stone.text, stone.member)


def touched_members(doc: Document, tx) -> Optional[set[str]]:
    """Members whose origin one undo step (an ``ops.Transaction``) may have changed, the same set whether it was
    just done, undone or redone: its members, the members of its groups and those its comments are placed by,
    and the owners of tombstones it added or removed.  None when the group order changed (refresh everything)."""
    if tx.pre_order is not None:
        return None
    post = tx.post or {}
    ids = set(tx.pre_members)
    for gid, before in tx.pre_groups.items():
        for group in (before, post.get("groups", {}).get(gid)):
            if isinstance(group, Group):
                ids.update(group.members)
        try:
            ids.update(doc.group(gid).members)
        except KeyError:
            pass
    for cid, before in tx.pre_comments.items():
        for comment in (before, post.get("comments", {}).get(cid), doc.comments.get(cid)):
            if isinstance(comment, Comment):
                ids.update(v for v in comment.position.values() if isinstance(v, str))
    if tx.pre_tombstones is not None:
        after = post.get("tombstones")
        after = doc.tombstones if after is None else after
        before_keys = {_stone_key(s) for s in tx.pre_tombstones}
        after_keys = {_stone_key(s) for s in after}
        ids.update(key[-1] for key in before_keys ^ after_keys if key[-1] is not None)
    return ids


class TextOrigins:
    """Per-episode cache of TextOrigin for tracked members; refresh whole or only the members an edit touched."""

    def __init__(self, doc: Document, sources: Mapping) -> None:
        self.doc = doc
        self.sources = sources
        self._origins: dict[str, TextOrigin] = {}
        self._stones: dict[Optional[str], list[Tombstone]] = {}
        self._stones_key: Optional[tuple[int, int]] = None
        self.refresh()

    def _stone_index(self) -> dict[Optional[str], list[Tombstone]]:
        key = (id(self.doc.tombstones), len(self.doc.tombstones))
        if key != self._stones_key:
            index: dict[Optional[str], list[Tombstone]] = {}
            for stone in self.doc.tombstones:
                index.setdefault(stone.member, []).append(stone)
            self._stones, self._stones_key = index, key
        return self._stones

    def _judge(self, member: Member) -> TextOrigin:
        return judge(member, self.sources, self._stone_index().get(member.id, ()), hidden_pieces(self.doc, member))

    def refresh(self, member_ids: Optional[Iterable[str]] = None) -> set[str]:
        """Recompute all members, or the given ones (gone or untracked ones are dropped).  Returns the ids whose
        result changed."""
        if member_ids is None:
            old, self._origins = self._origins, {}
            ids = set(old) | set(self.doc.members)
        else:
            old = {mid: self._origins.get(mid) for mid in member_ids}
            ids = set(old)
        changed = set()
        for mid in ids:
            member = self.doc.members.get(mid)
            result = self._judge(member) if member is not None and is_tracked(self.doc, member) else None
            if result is None:
                self._origins.pop(mid, None)
            else:
                self._origins[mid] = result
            if result != old.get(mid):
                changed.add(mid)
        return changed

    def apply_step(self, tx) -> set[str]:
        """Refresh after an undo step was done, undone or redone (a ``History`` listener's transaction); returns
        the member ids whose result changed."""
        if tx.pre_tombstones is not None:
            self._stones_key = None
        return self.refresh(touched_members(self.doc, tx))

    def pieces(self, member_id: str) -> Optional[tuple[list[tuple[str, str]], list[tuple[str, bool]]]]:
        """Display pieces for a side-by-side comparison, ``(original_pieces, current_pieces)``; None when the
        member is gone or not tracked."""
        member = self.doc.members.get(member_id)
        if member is None or member_id not in self._origins:
            return None
        original, _basis = original_pieces(member, self.sources, self._stone_index().get(member_id, ()),
                                           hidden_pieces(self.doc, member))
        return original, current_pieces(member)

    def get(self, member_id: str) -> Optional[TextOrigin]:
        return self._origins.get(member_id)

    def status(self, member_id: str) -> Optional[str]:
        origin = self._origins.get(member_id)
        return None if origin is None or origin.status == SAME else origin.status

    def group_status(self, group_id: str) -> Optional[str]:
        """CHANGED when any tracked line of the group changed, else NEW when any is new, else None."""
        try:
            members = self.doc.group(group_id).members
        except KeyError:
            return None
        statuses = {self.status(mid) for mid in members}
        return CHANGED if CHANGED in statuses else NEW if NEW in statuses else None

    def counts(self) -> dict[tuple[str, str], int]:
        """{(lane, status): number of tracked members}."""
        out: dict[tuple[str, str], int] = {}
        for mid, origin in self._origins.items():
            key = (self.doc.members[mid].lane, origin.status)
            out[key] = out.get(key, 0) + 1
        return out
