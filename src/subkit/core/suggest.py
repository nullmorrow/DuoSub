"""Read-only suggestions and display checks for saved projects.

SuggestResult.changes contains v1 changeset entries verbatim. The rule is the
prefix of each change ID. SuggestResult.notes contains separate info records.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass, field, replace
from fractions import Fraction
from graphlib import CycleError, TopologicalSorter
import re
from typing import Iterable

from ..ass.text import plain_text, tokenize
from ..model.document import Document, Group, Member
from ..textutil import is_han
from . import render_check
from .changeset import _current, episode_styles, member_time_sources
from .convert import DIALOGUE_ROLES
from .display import DisplayRules
from .export import ms_to_cs
from .merge import MergeSettings
from .ops import Editor
from .position import source_positioned
from .readonly import ReadOnlyEpisode, ReadOnlyProject
from .render_origin import SOURCE_TAGS_OFF, has_source_tags, source_events, source_id


RULES = ("top", "alt", "punct_scope", "variant", "flicker")
_EDGES = ("start", "end")
_HAND_SET = {"manual", "adopted"}
_TOP_POSITION = {"an", "pos"}
# Translator's notes: a 註 prefix, a language label (法語「…」), a gloss (…，意為「…」／…之意) or a
# "term：explanation" colon. A colon between digits is a time (2：13).
_TRANSLATOR_NOTE = re.compile(r"^(?:註|注|譯註|译注|[一-鿿]{1,4}[語语])|意[為为]|之意|(?<!\d)[:：]|[:：](?!\d)")
_PUNCT = frozenset(" 　，。、…！？!?「」『』（）《》・～")
_MAX_OVERLAP, _MIN_DURATION = 500, 800


@dataclass
class SuggestResult:
    changes: list[dict] = field(default_factory=list)
    notes: list[dict] = field(default_factory=list)


def _locator(eid, row, group):
    return dict(episode=eid, row=row, group=group.id)


def _change(rule, eid, row, group, suffix, expect, values, reason, confidence, **extra):
    return dict(id=f"{rule}-{eid}-{row}-{suffix}", **_locator(eid, row, group),
                expect=expect, set=values, reason=reason, confidence=confidence, **extra)


def _keep(rule, eid, row, group, reason, **detail):
    return dict(kind="info", rule=rule, **_locator(eid, row, group),
                decision="keep", reason=reason, **detail)


def _visible_groups(doc: Document):
    return ((row, group, doc.members_of(group)) for row, group in enumerate(doc.groups, 1)
            if "hidden" not in group.flags)


def _plain(member: Member) -> str:
    return "".join(run.text for run in member.runs if run.kind != "tag")


def _manual_position(members):
    return any(m.extra.get("pos_src") == "manual" for m in members)


def _top_source_tags(member, sources):
    # A provenance run may omit the position or font tags of its whole event.
    for sid, index in sorted(source_events(member)):
        if sid not in sources or not 0 <= index < len(sources[sid].events):
            continue
        tags = [tag for token in tokenize(sources[sid].events[index].text)
                if token.kind == "tags" for tag in token.tags]
        align = next((tag for tag in tags if (tag.name, tag.num()) in (("a", 6), ("an", 8))), None)
        size = next((tag for tag in tags if tag.name == "fs" and tag.num() is not None), None)
        if align and size:
            return align.raw + size.raw
    return ""


@dataclass(frozen=True)
class _Top:
    row: int
    group: Group
    translation: Member
    originals: list[Member]
    reason: str

    @property
    def weak(self):
        return self.group.kind == "sign"


def _top_candidates(episode):
    doc = episode.document
    bottom_times = [doc.group_time(group) for _, group, members in _visible_groups(doc)
                    if group.kind == "dialogue" and any(m.role == "dialogue" for m in members)]
    candidates = []
    for row, group, members in _visible_groups(doc):
        if any({"before_convert", "before_sign_convert"}.intersection(item.extra) for item in (group, *members)):
            continue
        if _manual_position(members):
            continue
        translation = [m for m in members if m.lane == "translation"]
        if len(translation) != 1:
            continue
        member, = translation
        if member.role != "sign" or not member.extra.get("source_style") or not (text := _plain(member).strip()):
            continue
        originals = [m for m in members if m.lane == "original" and m.role == "top"]
        if group.kind == "dialogue" and originals:
            tags = _top_source_tags(member, episode.sources)
            detail = f"（{tags}）" if tags else ""
            reason = f"原文是上方台词，译文仍是原字幕的画面字{detail}，改成上方台词"
            candidates.append(_Top(row, group, member, originals, reason))
        elif group.kind == "sign" and len(members) == 1 and not _TRANSLATOR_NOTE.search(text):
            tags = _top_source_tags(member, episode.sources)
            if tags and any(start < member.end and member.start < end for start, end in bottom_times):
                reason = f"上方小字（{tags}）与底部台词同时出现，可能是上方副对话。原为画面字"
                candidates.append(_Top(row, group, member, [], reason))
    return candidates


def _tally_top_positions(doc, candidates, counts):
    excluded = {candidate.row for candidate in candidates}
    for row, _, members in _visible_groups(doc):
        if row in excluded:
            continue
        for member in members:
            if member.role == "top" and member.overrides.get("pos") is not None:
                counts[member.lane][member.overrides.get("an"), tuple(member.overrides["pos"])] += 1


def _top_positions(counts):
    positions = {}
    for lane, counts_for_lane in counts.items():
        (an, pos), _ = counts_for_lane.most_common(1)[0]
        positions[lane] = {"pos": list(pos)}
        if an is not None:
            positions[lane]["an"] = an
    return positions


def _overrides(member, removed, added):
    return deepcopy({**{k: v for k, v in member.overrides.items() if k not in removed}, **added})


def _suggest_top(episode, candidates, positions, result):
    eid = episode.id
    styles = {**MergeSettings().styles, **(episode.settings().get("merge", {}).get("styles") or {})}
    style = styles["translation/top"]
    catalog = episode_styles(episode)
    weak = [candidate.group.id for candidate in candidates if candidate.weak]
    if weak:
        scratch = Editor(deepcopy(episode.document), episode.sources)
        scratch.convert_to_dialogue(weak, styles=styles)
    for candidate in candidates:
        row, group, member = candidate.row, candidate.group, candidate.translation
        if style not in catalog.template or (
                not candidate.weak and style in catalog.sources.get(source_id(member), ())):
            result.notes.append(_keep("top", eid, row, group, f"无法切换到模板样式「{style}」"))
            continue
        confidence = "low" if candidate.weak else "high"
        extra = {}
        if candidate.weak:
            change = _change("top", eid, row, group, "kind", {"kind": "sign", "position": "bottom"},
                             {"kind": "dialogue"}, candidate.reason, confidence)
            result.changes.append(change)
            extra["requires"] = [change["id"]]
            member = scratch.doc.members[member.id]
        expect = dict(role=member.role, style=member.style, overrides=deepcopy(member.overrides))
        values = dict(role="top", style=style,
                      overrides=_overrides(member, _TOP_POSITION | {"fn", "b", "move"},
                                           positions.get("translation", {})))
        if has_source_tags(member):
            expect["source_tags_off"] = bool(member.extra.get(SOURCE_TAGS_OFF))
            values["source_tags_off"] = True
        result.changes.append(_change("top", eid, row, group, "cn", expect, values,
                                      candidate.reason, confidence, member=member.id, **extra))
        position = positions.get("original")
        if position:
            for index, original in enumerate(candidate.originals, 1):
                overrides = _overrides(original, _TOP_POSITION, position)
                if overrides != original.overrides:
                    suffix = "jp" if index == 1 else f"jp{index}"
                    result.changes.append(_change("top", eid, row, group, suffix,
                                                  {"overrides": deepcopy(original.overrides)}, {"overrides": overrides},
                                                  "原文已在上方，统一为本季上方台词的位置", confidence,
                                                  member=original.id))


@dataclass(frozen=True)
class _Speech:
    row: int
    group: Group
    members: list[Member]
    times: tuple[int, int]
    roles: set[str]
    jsrc: tuple[int, int] | None
    characters: int
    cps: int

    def rate(self, duration):
        return self.characters * 1000 / max(duration, 1)


def _speech_spans(episode):
    for row, group, members in _visible_groups(episode.document):
        lines = [(m, _plain(m)) for m in members if m.role in DIALOGUE_ROLES]
        lines = [(m, text) for m, text in lines if text.strip()]
        if not lines:
            continue
        starts, ends = zip(*((m.start, m.end) for m, _ in lines))
        cn = next((text for m, text in lines if m.lane == "translation"), "")
        jp = next((text for m, text in lines if m.lane == "original"), "")
        sources = episode.sources
        refs = {(r.src, r.e) for m, _ in lines if m.lane == "original" for r in m.runs
                if r.kind == "text" and r.src in sources and r.e is not None
                and 0 <= r.e < len(sources[r.src].events)}
        events = [sources[sid].events[index] for sid, index in refs]
        jsrc = (min(e.start for e in events), max(e.end for e in events)) if events else None
        yield _Speech(row, group, members, (min(starts), max(ends)), {m.role for m, _ in lines},
                      jsrc, sum(char not in _PUNCT for char in (cn or jp)), 9 if cn else 13)


@dataclass(frozen=True)
class _Move:
    edge: str
    value: int
    agrees: bool | None
    reason: str


def _safe_times(doc, speech, moved):
    """Match the group setter's reach, including members outside the speech span."""
    if doc.group_time(speech.group) != speech.times:
        return False
    for m in speech.members:
        sources = member_time_sources(m)
        if m.role == "comment":
            if ("start" in moved and m.start < moved["start"]) or ("end" in moved and m.end > moved["end"]):
                return False
            continue
        if any(getattr(m, edge) != value and sources[edge] in _HAND_SET for edge, value in moved.items()):
            return False
        # A start past this member's end makes Editor move the unspecified end,
        # even when the group as a whole would still have enough time.
        if moved.get("start", m.start) >= m.end or moved.get("end", m.end) <= moved.get("start", m.start):
            return False
    return True


def _duration_ok(speech, new, old):
    return ((new >= _MIN_DURATION or (new >= 500 and 10 * new >= 9 * old)) and speech.rate(new) <= speech.cps)


def _alt_plan(doc, candidate, neighbours):
    start, end = candidate.times
    times = {candidate.row: candidate.times, **{n.row: n.times for n in neighbours}}
    moves = defaultdict(dict)
    for neighbour in neighbours:
        ns, ne = neighbour.times
        if (start <= ns and ne <= end) or (ns <= start and end <= ne):
            return {}, f"与第 {neighbour.row} 行同时说话（时间完全包在一起）", []
        overlap = min(end, ne) - max(start, ns)
        if overlap > _MAX_OVERLAP:
            return {}, f"与第 {neighbour.row} 行重叠 {overlap} 毫秒", []
    for neighbour in sorted(neighbours, key=lambda n: n.times[0]):
        first, second = (neighbour, candidate) if neighbour.times[0] <= start else (candidate, neighbour)
        fs, fe = times[first.row]
        ss, se = times[second.row]
        if ss - fe >= 0:
            continue
        cut, delay = ss, fe
        split = first.jsrc and second.jsrc and first.jsrc != second.jsrc
        options = (
            ("end", first, cut, fe, cut - fs, se - ss,
             first.jsrc[1] <= ss + 100 if split else False, first.jsrc[1] <= cut + 100 if split else None),
            ("start", second, delay, ss, fe - fs, se - delay,
             second.jsrc[0] >= fe - 100 if split else False, second.jsrc[0] >= delay - 100 if split else None),
        )
        feasible = []
        for edge, mover, value, old, d1, d2, score_agrees, agrees in options:
            duration, old_duration = (d1, fe - fs) if edge == "end" else (d2, se - ss)
            changed = {key: move.value for key, move in moves.get(mover.row, {}).items()}
            changed[edge] = value
            if (_duration_ok(mover, duration, old_duration) and (agrees is True or abs(value - old) <= 250)
                    and _safe_times(doc, mover, changed)):
                delta = value - mover.times[_EDGES.index(edge)]
                label = "结束" if edge == "end" else "开始"
                agreement = {True: "与日文原轴一致", False: "与日文原轴不一致", None: "无可比较的日文原轴"}[agrees]
                overlap = min(end, neighbour.times[1]) - max(start, neighbour.times[0])
                reason = (f"第 {candidate.row} 行与第 {neighbour.row} 行重叠 {overlap} 毫秒，"
                          f"调整第 {mover.row} 行{label} {delta:+d} 毫秒（{agreement}）")
                feasible.append(((score_agrees, min(d1, d2)), mover, _Move(edge, value, agrees, reason)))
        if not feasible:
            detail = [{"row": mover.row, "edge": edge, "new": value, "durations": [d1, d2],
                       "cps": [round(first.rate(d1), 1), round(second.rate(d2), 1)]}
                      for edge, mover, value, _, d1, d2, _, _ in options]
            cut_result, delay_result = (f"{d['durations'][0]}／{d['durations'][1]} 毫秒、"
                                        f"{d['cps'][0]:g}／{d['cps'][1]:g} 字/秒" for d in detail)
            return {}, f"与第 {neighbour.row} 行的重叠无法安全消除。提前结束后为 {cut_result}，推迟开始后为 {delay_result}", detail
        _, mover, move = max(feasible, key=lambda option: option[0])
        moves[mover.row][move.edge] = move
        ms, me = times[mover.row]
        times[mover.row] = (move.value, me) if move.edge == "start" else (ms, move.value)
    return moves, "", []


def _move_confidence(moves):
    return "high" if all(move.agrees is True for move in moves) else "medium"


def _alt_dependencies(plans):
    return {row: [other for other in planned if other != row] for row, planned in plans.items()}


def _suggest_alt(episode, result):
    doc, eid = episode.document, episode.id
    spans = {span.row: span for span in _speech_spans(episode)}
    bottom = [span for span in spans.values() if "top" not in span.roles]
    plans = {}
    claimed = defaultdict(dict)
    for row, candidate in spans.items():
        if candidate.group.kind != "dialogue" or "alt" not in candidate.roles:
            continue
        if _manual_position(candidate.members):
            result.notes.append(_keep("alt", eid, row, candidate.group, "手选的底部第二人"))
            continue
        blocked = next((m for m in candidate.members if m.role not in DIALOGUE_ROLES
                        or source_positioned(m, episode.sources)), None)
        if blocked is not None:
            result.notes.append(_keep("alt", eid, row, candidate.group, "组内有画面字、注释或原字幕定位，无法移到底部",
                                      member=blocked.id))
            continue
        start, end = candidate.times
        neighbours = [n for n in bottom if n is not candidate and n.times[0] < end and start < n.times[1]]
        moves, reason, options = _alt_plan(doc, candidate, neighbours)
        if reason:
            result.notes.append(_keep("alt", eid, row, candidate.group, reason, **({"options": options} if options else {})))
            continue

        conflict = None
        for other, edges in moves.items():
            existing = claimed.get(other, {})
            conflict = next((owner for edge, (old, owner) in existing.items()
                             if edge in edges and old.value != edges[edge].value), None)
            if conflict is not None:
                break
            if existing.keys() - edges.keys() and edges.keys() - existing.keys():
                merged = {edge: move.value for edge, (move, _) in existing.items()}
                merged.update({edge: move.value for edge, move in edges.items()})
                speech = spans[other]
                combined = merged["end"] - merged["start"]
                if not (_duration_ok(speech, combined, speech.times[1] - speech.times[0])
                        and _safe_times(doc, speech, merged)):
                    conflict = next(iter(existing.values()))[1]
                    break
        if conflict is None:
            # A neighbour that also moves to bottom carries its time in its
            # position entry. Reject cycles before emitting any of these entries.
            try:
                TopologicalSorter(_alt_dependencies({**plans, row: moves})).prepare()
            except CycleError as error:
                conflict = next(other for other in error.args[1] if other != row)
        if conflict is not None:
            result.notes.append(_keep("alt", eid, row, candidate.group, f"与第 {conflict} 行的建议冲突",
                                      conflict_row=conflict))
            continue
        plans[row] = moves
        for other, edges in moves.items():
            for edge, move in edges.items():
                claimed[other].setdefault(edge, (move, row))

    def suffix(row):
        return "pos" if row in plans else "time"

    dependencies = _alt_dependencies(plans)
    for row in sorted(plans.keys() | claimed.keys()):
        group = spans[row].group
        expect = {key: _current(doc, group, None, key) for key in ("kind", "position")}
        values = {}
        changes = [move for move, _ in claimed.get(row, {}).values()]
        for move in changes:
            expect[move.edge] = _current(doc, group, None, move.edge)
            source = f"{move.edge}_src"
            expect[source] = _current(doc, group, None, source)
            values[move.edge] = move.value
        extra = {}
        if row in plans:
            values["position"] = "bottom"
            changes.extend(move for edges in plans[row].values() for move in edges.values())
            if dependencies[row]:
                extra["requires"] = [f"alt-{eid}-{other}-{suffix(other)}" for other in dependencies[row]]
        reason = "。".join(dict.fromkeys(move.reason for move in changes))
        if not reason:
            reason = "同时没有别的底部台词，可直接移到底部"
        result.changes.append(_change("alt", eid, row, group, suffix(row), expect, values,
                                      reason, _move_confidence(changes), **extra))


@dataclass(frozen=True)
class _FlickerMove:
    issue: render_check.Issue
    row: int
    group: Group
    edge: str
    value: int
    target: str
    members: tuple[Member, ...]


def _flicker_note(result, episode, groups, issue, reason, **detail):
    row, group = groups[issue.group]
    result.notes.append(_keep("flicker", episode.id, row, group, reason, gap_ms=issue.detail["gap_ms"],
                              previous_row=issue.detail["previous_row"], **detail))


def _flicker_move(doc, groups, issue):
    previous = groups[issue.detail["previous_group"]]
    following = groups[issue.group]
    before = [m for m in doc.members_of(previous[1]) if m.role != "comment"]
    after = [m for m in doc.members_of(following[1]) if m.role != "comment"]
    if not any(member_time_sources(m)["end"] == "manual" for m in before):
        (row, group), edge, members, neighbours, opposite = previous, "end", before, after, "start"
    elif not any(member_time_sources(m)["start"] == "manual" for m in after):
        (row, group), edge, members, neighbours, opposite = following, "start", after, before, "end"
    else:
        return None, "两边都是手调"

    lanes = issue.detail["lanes"]
    values = {getattr(m, opposite) for m in neighbours if m.lane in lanes and m.role in DIALOGUE_ROLES}
    uneven = "两栏时间不同，请手动处理"
    if len(values) != 1:
        return None, uneven
    target = "group"
    if len({getattr(m, edge) for m in members}) != 1:
        if len(lanes) != 1:
            return None, uneven
        target = next(iter(lanes))
        members = [m for m in members if m.lane == target]
        if len({getattr(m, edge) for m in members}) != 1:
            return None, uneven
    value, = values
    return _FlickerMove(issue, row, group, edge, value, target, tuple(members)), ""


def _short_pairs(lines, limit, runner):
    return {(previous.index, line.index): (previous, line)
            for previous, line, gap in render_check._lane_pairs(
                (line for line in lines if line.duration_ms > 0), runner)
            if 0 < gap < limit}


def _overlap(a, b):
    return (a.duration_ms > 0 and b.duration_ms > 0
            and max(a.event.start, b.event.start) < min(a.event.end, b.event.end))


def _simulate_flicker(lanes, move, limit, runner):
    """Project the setter onto release event times, keeping untimed base lines for the simulation."""
    edge, value = move.edge, move.value
    if any((value >= m.end if edge == "start" else value <= m.start) for m in move.members):
        return None
    mids = {m.id for m in move.members}
    shown = max(0, ms_to_cs(value))
    projected = lanes.copy()
    for lane in {m.lane for m in move.members}:
        before = lanes.get(lane, ())
        after = []
        for line in before:
            if line.member.id in mids:
                if getattr(line.event, edge) != max(0, ms_to_cs(getattr(line.member, edge))):
                    # Timed effects need their own event boundaries preserved.
                    return None
                line = replace(line, event=replace(line.event, **{edge: shown}))
            after.append(line)
        for line, new in zip(before, after):
            if line is new:
                continue
            if any(other.group.id != move.group.id and _overlap(new, other_after) and not _overlap(line, other)
                   for other, other_after in zip(before, after)):
                return None
        old_pairs = _short_pairs(before, limit, runner)
        new_pairs = _short_pairs(after, limit, runner)
        if any(move.group.id in (a.group.id, b.group.id)
               for pair, (a, b) in new_pairs.items() if pair not in old_pairs):
            return None
        projected[lane] = after
    return projected


def _touches(lanes, pairs):
    by_index = {line.index: line for lines in lanes.values() for line in lines}
    return all(by_index[a].duration_ms > 0 and by_index[b].duration_ms > 0
               and by_index[a].event.end == by_index[b].event.start for a, b in pairs)


def _with_alt_times(lanes, alt_changes):
    times = defaultdict(dict)
    for change in alt_changes:
        for edge in _EDGES:
            if edge in change["set"]:
                times[change["group"]][edge] = ms_to_cs(change["set"][edge])
    if not times:
        return lanes
    return {lane: [replace(line, event=replace(line.event, **times[line.group.id]))
                   if line.group.id in times else line for line in lines]
            for lane, lines in lanes.items()}


def _suggest_flicker(episode, alt_changes, result):
    doc, eid = episode.document, episode.id
    groups = {group.id: (row, group) for row, group in enumerate(doc.groups, 1) if "hidden" not in group.flags}
    if not groups:
        return
    runner = render_check._CheckRun(None)
    ass, report = render_check._export_for_check(episode, "traditional", runner)
    lines = render_check._owned_lines(ass, report, doc, groups, include_untimed=True)
    lanes = defaultdict(list)
    for line, _ in render_check._timing_lines(lines, runner, include_untimed=True):
        lanes[line.member.lane].append(line)
    visible = {lane: [line for line in lines if line.duration_ms > 0] for lane, lines in lanes.items()}
    settings = render_check.RenderCheckSettings()
    issues = list(render_check._flicker_issues(episode, visible, settings, runner))
    if not issues:
        return
    limit = settings.flicker_gap_frames * 1000 / Fraction(issues[0].detail["fps"])
    pairs = defaultdict(list)
    for lines in lanes.values():
        for pair, (previous, line) in _short_pairs(lines, limit, runner).items():
            pairs[previous.group.id, line.group.id].append(pair)

    candidates = defaultdict(list)
    for issue in issues:
        move, reason = _flicker_move(doc, groups, issue)
        if move is None:
            _flicker_note(result, episode, groups, issue, reason)
        else:
            candidates[move.group.id, move.edge].append(move)

    alt_edges = {(c["group"], edge): c["id"] for c in alt_changes for edge in _EDGES if edge in c["set"]}
    projected, fixed = _with_alt_times(lanes, alt_changes), []
    lane_changes = {}
    for key, moves in candidates.items():
        move = moves[0]
        problem = ""
        detail = {}
        if key in alt_edges or len({m.value for m in moves}) > 1:
            problem = "与其他建议改同一端"
            detail = {"conflict_edge": move.edge, "conflict_row": move.row}
            if key in alt_edges:
                detail["conflict_change"] = alt_edges[key]
            else:
                detail["conflict_values"] = sorted({m.value for m in moves})
        elif len({m.target for m in moves}) > 1:
            problem = "两栏时间不同，请手动处理"
        elif move.target != "group" and move.group.id in lane_changes:
            # A changeset permits only one time_target field per group.
            problem = "同组已有分栏时间建议"
            detail = {"conflict_change": lane_changes[move.group.id]}
        if not problem:
            wanted = [pair for m in moves for pair in pairs[m.issue.detail["previous_group"], m.issue.group]]
            alone = _simulate_flicker(lanes, move, limit, runner)
            combined = alone if projected is lanes else _simulate_flicker(projected, move, limit, runner)
            if alone is None or combined is None or not (
                    _touches(alone, wanted) and _touches(combined, fixed + wanted)):
                problem = "接上后会和别的行重叠或留下短空隙"
        if problem:
            for candidate in moves:
                _flicker_note(result, episode, groups, candidate.issue, problem, **detail)
            continue

        projected = combined
        fixed.extend(wanted)
        edge = move.edge
        source = f"{edge}_src"
        expect = {field: _current(doc, move.group, None, field) for field in (edge, source)}
        values = {edge: move.value}
        if move.target != "group":
            values["time_target"] = move.target
        amount = abs(move.value - getattr(move.members[0], edge))
        action = "结束延长" if edge == "end" else "开始提前"
        first, second = move.issue.detail["previous_row"], move.issue.row
        row = second if edge == "end" else first
        reason = (f"第 {first} 行和第 {second} 行间隔 {move.issue.detail['gap_ms']} 毫秒，"
                  f"少于 {settings.flicker_gap_frames} 帧：第 {move.row} 行{action} {amount} 毫秒，与第 {row} 行接上")
        change = _change("flicker", eid, move.row, move.group, edge, expect, values, reason, "high")
        result.changes.append(change)
        if move.target != "group":
            lane_changes[move.group.id] = change["id"]


def _translation_events(episode, direction=None):
    ass, report = episode.build_export(zh_direction=direction)
    members = episode.document.members
    by_member = defaultdict(list)
    for event, owner in zip(ass.events, report.owners, strict=True):
        mid = owner.get("member")
        if event.is_dialogue and owner.get("kind") == "base" and members[mid].lane == "translation":
            by_member[mid].append((event.text, owner["source_text"]))
    return by_member


def _punctuation_note(episode, translation, rule, current):
    scopes = {key: [*kinds, "other"] for key in ("scope_chars", "scope_fonts")
              if "other" not in (kinds := getattr(rule, key))}
    candidates = [(row, group, member.id) for row, group, member in translation
                  if DisplayRules.kind_for(member) == "other"]
    if not scopes or not candidates:
        return None
    data = deepcopy(episode.data)
    settings = data.setdefault("settings", {})
    punctuation = settings.setdefault("display", {}).setdefault("punctuation", {})
    punctuation.setdefault("translation", {}).update(scopes)
    expanded = _translation_events(replace(episode, data=data))
    original = current()
    affected = [(row, group) for row, group, mid in candidates
                if [text for text, _ in original.get(mid, ())] != [text for text, _ in expanded.get(mid, ())]]
    if not affected:
        return None
    row, group = affected[0]
    rows = list(dict.fromkeys(row for row, _ in affected))[:10]
    paths = [f"settings.display.punctuation.translation.{key}" for key in scopes]
    reason = f"把「屏幕字等」加入译文标点范围后，{len(affected)} 个成员的导出文字会变。设置位置：" + " / ".join(paths)
    return dict(kind="info", rule="punct_scope", **_locator(episode.id, row, group),
                decision="review", reason=reason, count=len(affected), rows=rows, settings=paths)


def _variant_notes(episode, translation, direction, events):
    preferred, other = ("gb2312", "big5") if direction == "simplified" else ("big5", "gb2312")
    for row, group, member in translation:
        # Karaoke effects can split each glyph into several events. Their owners
        # retain the display text of the full line, in reading order.
        lines = dict.fromkeys(source for _, source in events.get(member.id, ()))
        chars = [char for char in dict.fromkeys(char for line in lines for char in plain_text(line))
                 if is_han(char) and not char.encode(preferred, errors="ignore") and char.encode(other, errors="ignore")]
        if chars:
            label = "简体" if direction == "simplified" else "繁体"
            yield dict(kind="info", rule="variant", **_locator(episode.id, row, group),
                       member=member.id, direction=direction, chars=chars, decision="review",
                       reason=f"{label}输出用字需确认：" + "、".join(chars))


def _suggest_info(episode, enabled, result):
    translation = [(row, group, member) for row, group, members in _visible_groups(episode.document)
                   for member in members if member.lane == "translation"]
    if not translation:
        return
    display = DisplayRules.from_settings(episode.settings())
    exports = {}

    def events(direction):
        if direction not in exports:
            exports[direction] = _translation_events(episode, None if direction == "off" else direction)
        return exports[direction]

    punctuation = dict(display.punctuation).get("translation")
    if "punct_scope" in enabled and punctuation is not None:
        note = _punctuation_note(episode, translation, punctuation, lambda: events(display.direction))
        if note is not None:
            result.notes.append(note)
    if "variant" in enabled:
        for direction in ("simplified", "traditional"):
            result.notes.extend(_variant_notes(episode, translation, direction, events(direction)))


def suggest(project: ReadOnlyProject, episode_ids: Iterable[str], rules: Iterable[str] = RULES) -> SuggestResult:
    """Suggest changes for canonical episode IDs, in project and document order."""
    selected, enabled = set(episode_ids), set(rules)
    if unknown := enabled.difference(RULES):
        raise ValueError("未知建议规则：" + "、".join(sorted(unknown)))
    if unknown := selected.difference(project.episode_ids()):
        raise ValueError("找不到集：" + "、".join(sorted(unknown)))
    result = SuggestResult()
    if not selected or not enabled:
        return result
    entries = project.data.get("episodes", [])
    order = {entry["id"]: index for index, entry in enumerate(entries)}
    seasons = {entry.get("season") for entry in entries if entry["id"] in selected}
    counts = defaultdict(lambda: defaultdict(Counter))
    top_work = []
    for entry in entries:
        eid, season = entry["id"], entry.get("season")
        scan_top = "top" in enabled and season in seasons
        if not scan_top and eid not in selected:
            continue
        episode = ReadOnlyEpisode.open(project, project.root / entry["path"])
        if episode.document is None:
            continue
        if scan_top:
            candidates = _top_candidates(episode)
            _tally_top_positions(episode.document, candidates, counts[season])
            if candidates and eid in selected:
                top_work.append((episode, candidates, season))
        if eid in selected:
            offset = len(result.changes)
            if "alt" in enabled:
                _suggest_alt(episode, result)
            if "flicker" in enabled:
                _suggest_flicker(episode, result.changes[offset:], result)
            if enabled & {"punct_scope", "variant"}:
                _suggest_info(episode, enabled, result)
    for episode, candidates, season in top_work:
        _suggest_top(episode, candidates, _top_positions(counts[season]), result)
    for records in (result.changes, result.notes):
        records.sort(key=lambda item: (order[item["episode"]], item["row"]))
    return result
