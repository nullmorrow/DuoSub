"""Original captions around the current group (REQUIREMENTS 二.4: the original is always visible)."""

from __future__ import annotations

import html
from collections import defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from typing import Optional

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtWidgets import QTextBrowser

from subkit.core.suggestions import VERDICT_LABELS, VERDICT_NAMES
from subkit.core.text_history import TextHistory, VersionEntry
from subkit.core.text_origin import CHANGED, DELETED, HIDDEN, NEW, TextOrigins, current_text
from subkit.languages import lane_label
from subkit.model.document import Document, Group, Member
from subkit.model.source import Source


DELETED_STYLE = "color:#cf222e;text-decoration:line-through"
HIDDEN_STYLE = "color:#b35900;text-decoration:underline"
TYPED_STYLE = "color:#1a7f37;text-decoration:underline"


def _piece_html(text: str, style: str = "") -> str:
    text = html.escape(text).replace("\n", "<br>")
    return f"<span style='{style}'>{text}</span>" if style else text


def _fmt(ms: int) -> str:
    return f"{ms // 60000}:{ms % 60000 / 1000:06.3f}"


def _version_diff(previous: str | None, current: str | None) -> str:
    current = current or ""
    if previous is None:
        return _piece_html(current)
    parts = []
    for kind, a, b, c, d in SequenceMatcher(None, previous, current, autojunk=False).get_opcodes():
        if kind in ("delete", "replace"):
            parts.append(_piece_html(previous[a:b], DELETED_STYLE))
        if kind in ("equal", "insert", "replace"):
            parts.append(_piece_html(current[c:d], "" if kind == "equal" else TYPED_STYLE))
    return "".join(parts)


def _version_time(at: str | None) -> str:
    if not at:
        return ""
    try:
        return datetime.fromisoformat(at).strftime("%m-%d %H:%M")
    except ValueError:
        return ""


def _version_link(action: str, mid: str, rid: str, label: str) -> str:
    anchor = html.escape(f"{action}:{mid}:{rid}")
    return f"<a href='{anchor}'>{label}</a>"


class SourcePanel(QTextBrowser):
    help_anchor = "review"
    groupRequested = Signal(str)
    revertRequested = Signal(str, str)
    adoptRequested = Signal(str, str)
    keepToolRequested = Signal(str, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setOpenLinks(False)
        self.anchorClicked.connect(self._clicked)
        self.doc: Optional[Document] = None
        self.sources: dict[str, Source] = {}
        self.origins: Optional[TextOrigins] = None
        self.history: Optional[TextHistory] = None
        self.languages: dict[str, str] = {}
        self._owner: dict[tuple[str, int, int], str] = {}

    def set_data(self, doc: Optional[Document], sources: dict[str, Source],
                 origins: Optional[TextOrigins] = None, *, languages=None, history: Optional[TextHistory] = None) -> None:
        self.doc, self.sources, self.origins = doc, sources, origins
        self.history = history
        self.languages = dict(languages or {})

    def _clicked(self, url: QUrl) -> None:
        action, _, target = url.toString().partition(":")
        if action == "g" and target:
            self.groupRequested.emit(target)
        elif action in ("revert", "keep", "adopt"):
            mid, _, rid = target.partition(":")
            if mid and rid:
                if action == "revert":
                    self.revertRequested.emit(mid, "" if rid == "0" else rid)
                elif action == "keep":
                    self.keepToolRequested.emit(mid, rid)
                else:
                    self.adoptRequested.emit(mid, rid)

    def _suggestion_paragraph(self, member: Member, entry: VersionEntry, suggestion: dict, state: str,
                              entries: list[VersionEntry], adoptions: dict[str, int]) -> str:
        verdict = suggestion["verdict"]
        fields = (VERDICT_LABELS[verdict], suggestion.get("author"), suggestion.get("batch"),
                  suggestion.get("reason"), f"裁定：{VERDICT_NAMES[verdict]}",
                  suggestion.get("decided_by"), suggestion.get("verdict_reason"))
        line = " · ".join(_piece_html(field) for field in fields if field)
        line += " · " + _version_diff(entry.text, suggestion["text"])
        if verdict == "rewritten" and suggestion.get("adopted_text") is not None:
            rewritten = next((version for version in entries[entry.number + 1:]
                              if version.text == suggestion["adopted_text"]), None)
            if rewritten is not None:
                line += f" · 改写后写入的是第 {rewritten.number} 版"
        if state == "adopted" and suggestion["id"] in adoptions:
            line += f" · 已改用（第 {adoptions[suggestion['id']]} 版）"
        elif state == "open":
            line += "   " + _version_link("adopt", member.id, suggestion["id"], "改用这一版")
        return f"<p style='margin-left:2em;color:#8c959f;white-space:pre-wrap'>{line}</p>"

    def _versions(self, member: Member, status: str | None) -> list[str]:
        entries = self.history.version_list(member, self.doc, self.sources, include_prehistory=True)
        suggestions = self.history.suggestions_for(member, entries) if self.history.has_suggestions else {}
        blocks = []
        if status not in (CHANGED, NEW):
            if not suggestions and (status is None or not any(entry.record_id for entry in entries)):
                return []
            lane = html.escape(lane_label(member.lane, self.languages))
            blocks.append(f"<p><strong>{lane} · 现在与原字幕相同</strong></p>")
        overwritten = self.history.overwritten_record(member)
        if overwritten is not None:
            manual = overwritten["manual"]
            links = []
            if manual is not None:
                links.append(_version_link("revert", member.id, manual["id"], "退回到手改版"))
            links.append(_version_link("keep", member.id, overwritten["tool"]["id"], "保留工具版本"))
            blocks.append(f"<p>手改被工具覆盖：{'　'.join(links)}</p>")
        states = {record["id"]: self.history.suggestion_state(record, member)
                  for records in suggestions.values() for record in records}
        count = sum(state == "open" for state in states.values())
        extra = f" · 另有 {count} 条未采纳的建议" if count else ""
        blocks.append(f"<p>版本（共 {len(entries)} 版{extra}）</p>")
        current = current_text(member)
        adoptions = {}
        if suggestions:
            for entry in entries:
                if entry.record_id and not entry.undone:
                    adopted = self.history.record(entry.record_id).get("adopted_suggestion")
                    if adopted is not None:
                        adoptions[adopted] = entry.number
        for index, entry in enumerate(entries):
            if entry.separator:
                blocks.append(f"<p style='color:#8c959f;font-style:italic'>{_piece_html(entry.separator)}</p>")
            writer = f"回填 · {entry.writer}" if entry.backfilled else entry.writer
            when = entry.span if entry.backfilled else _version_time(entry.at)
            fields = (f"第 {entry.number} 版", writer, entry.batch_label, entry.reason, when)
            line = " · ".join(_piece_html(field) for field in fields if field) + " · " + _version_diff(entry.previous_text, entry.text)
            if entry.note:
                line += " · " + _piece_html(entry.note, "color:#8c959f;font-style:italic")
            style = "white-space:pre-wrap"
            if entry.undone:
                line += "（已撤销）"
                style += ";color:#8c959f"
            rid = "0" if entry.number == 0 else entry.record_id
            if rid and entry.text is not None and entry.text != current:
                line += "   " + _version_link("revert", member.id, rid, "退回到这一版")
            blocks.append(f"<p style='{style}'>{line}</p>")
            for suggestion in suggestions.get(index, ()):
                blocks.append(self._suggestion_paragraph(member, entry, suggestion, states[suggestion["id"]],
                                                         entries, adoptions))
        return blocks

    def _comparison(self, g: Group) -> list[str]:
        if self.origins is None:
            return []
        blocks = []
        original_styles = {DELETED: DELETED_STYLE, HIDDEN: HIDDEN_STYLE}
        show_versions = self.history is not None and (self.history.has_records or self.history.has_suggestions)
        for mid in g.members:
            origin = self.origins.get(mid)
            status = origin.status if origin is not None else None
            member = self.doc.members[mid]
            if status not in (CHANGED, NEW):
                if show_versions:
                    blocks.extend(self._versions(member, status))
                continue
            original, current = self.origins.pieces(mid)
            lane = html.escape(lane_label(member.lane, self.languages))
            label = "改过" if status == CHANGED else "新增"
            now = "".join(_piece_html(text, TYPED_STYLE if typed else "") for text, typed in current)
            block = f"<strong>{lane} · {label}</strong><br>现在：{now}"
            if status == CHANGED:
                before = "".join(_piece_html(text, original_styles.get(kind, "")) for text, kind in original)
                block += f"<br>原字幕：{before}"
            blocks.append(f"<p style='white-space:pre-wrap'>{block}</p>")
            if show_versions:
                blocks.extend(self._versions(member, status))
        return blocks

    def show_group(self, g: Optional[Group], *, context: int = 3) -> None:
        if self.doc is None or g is None:
            self.setHtml("")
            return
        doc = self.doc
        # character ownership for the events we show
        used: dict[tuple[str, int], list[tuple[int, int, str, str]]] = defaultdict(list)
        events: dict[str, set[int]] = defaultdict(set)
        for mid in g.members:
            for r in doc.members[mid].runs:
                if r.src is not None:
                    events[r.src].add(r.e)
        for cid in g.comments:
            for r in doc.comments[cid].runs:
                if r.src is not None:
                    events[r.src].add(r.e)
        for grp in doc.groups:
            for mid in grp.members:
                for r in doc.members[mid].runs:
                    if r.src is not None and r.kind != "sep":
                        used[(r.src, r.e)].append((r.a, r.b, grp.id, "cur" if grp.id == g.id else "other"))
            for cid in grp.comments:
                for r in doc.comments[cid].runs:
                    if r.src is not None:
                        used[(r.src, r.e)].append((r.a, r.b, grp.id, "hidden"))
        for t in doc.tombstones:
            used[(t.src, t.e)].append((t.a, t.b, "", "deleted"))
        parts = ["<div style='font-family:\"Yu Gothic UI\",\"Microsoft YaHei UI\"; font-size:12pt'>"]
        comparison = self._comparison(g)
        parts.extend(comparison)
        for sid in sorted(events, key=lambda s: (self.sources[s].lane != "original", s)):
            src = self.sources.get(sid)
            if src is None:
                continue
            idx = sorted(events[sid])
            lo, hi = max(0, idx[0] - context), min(len(src.events), idx[-1] + context + 1)
            lane = "原声" if src.lane == "original" else "翻译"
            parts.append(f"<p style='color:#57606a;margin:4px 0'>【{lane}原文 {html.escape(src.id)}：{html.escape(src.path.split('/')[-1])}】</p>")
            for e in range(lo, hi):
                ev = src.events[e]
                spans = {k: s for s in src.spans_of(e) for k in range(s.a, s.b)}
                own = used.get((sid, e), [])
                link_gid = next((x[2] for x in own if x[2]), "")
                cue = ev.cue or str(e + 1)
                head = f"#{cue}  {_fmt(ev.start)}–{_fmt(ev.end)}"
                bg = "#eef6ff" if e in events[sid] else "transparent"
                html_chars = []
                for k, ch in enumerate(ev.text):
                    c = html.escape(ch) if ch != "\n" else "<br>"
                    kinds = [x[3] for x in own if x[0] <= k < x[1]]
                    if k in spans:
                        c = f"<span style='color:#8c959f'>{c}</span>"
                    elif "deleted" in kinds:
                        c = f"<span style='{DELETED_STYLE}'>{c}</span>"
                    elif "hidden" in kinds:
                        c = f"<span style='{HIDDEN_STYLE}'>{c}</span>"
                    elif "cur" in kinds:
                        c = f"<span style='color:#0550ae;font-weight:600'>{c}</span>"
                    html_chars.append(c)
                body = "".join(html_chars)
                parts.append(f"<div style='background:{bg};padding:2px 4px;margin:1px 0'>"
                             f"<a href='g:{link_gid}' style='color:#6e7781;text-decoration:none'>{head}</a><br>{body}</div>")
        parts.append("<p style='color:#8c959f;font-size:9pt'>蓝色：本组使用的文字；灰色：说话人标签等元数据；橙色下划线：未渲染（可恢复）；"
                     "红色删除线：已删除。点时间跳到那一组。"
                     + ("绿色下划线：打进去的字。" if comparison else "") + "</p></div>")
        self.setHtml("".join(parts))
