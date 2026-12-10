"""Read-only checks of the two release ASS directions."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from subprocess import SubprocessError
from typing import Any

from ..ass import AssDocument, Event
from ..ass.resample import is_scroll_effect
from ..ass.tags import KARAOKE_TAGS
from ..ass.text import VisibleText, tokenize
from ..flicker import FALLBACK_FPS, FLICKER_GAP_FRAMES, fps_from_metadata
from ..model.document import Group, Member
from ..proc import CancelledError, KillableRun
from ..ruby.measure import Measurer, layout_tokens, style_reset
from . import fontcheck
from .layout_index import LayoutIndex
from .merge import MergeSettings
from .readonly import ReadOnlyEpisode
from .render_collisions import build_collision_events, place
from .workspace import Episode


DIRECTIONS = ("traditional", "simplified")
KINDS = (
    "missing_glyph", "scroll_unfinished", "bad_combo", "reading_speed", "short_duration", "flicker_gap",
    "out_of_frame", "overlap", "stack", "wrap", "font_size",
)
_TIMING_KINDS = frozenset(("reading_speed", "short_duration", "flicker_gap"))
_GEOMETRY_KINDS = frozenset(KINDS[6:])
_DIALOGUE_ROLES = frozenset(("dialogue", "top", "alt"))
_DELAY = re.compile(r"\s*([+-]?[0-9]+)")
_FALLBACK_FPS = FALLBACK_FPS
_ANNOTATION_LABELS = {"ruby": "振假名", "pinyin": "拼音", "gloss": "注释"}


@dataclass(frozen=True)
class RenderCheckSettings:
    cps_zh: float = 9
    cps_ja: float | None = None
    min_duration_ms: int = 500
    flicker_gap_frames: int = FLICKER_GAP_FRAMES
    out_of_frame_px: float = 2
    overlap_ms: int = 120
    overlap_px: float = 4
    wrap_lines: int = 3
    font_size_min_ratio: float = 0.5
    font_size_max_ratio: float = 2


@dataclass(frozen=True)
class Issue:
    episode: str
    row: int
    group: str
    member: str | None
    kind: str
    direction: str | None
    severity: str
    start: int
    detail: dict[str, Any]
    summary: str


class RenderCheckError(RuntimeError):
    """A required check could not be performed."""


@dataclass(frozen=True)
class _Line:
    event: Event
    row: int
    group: Group
    member: Member | None
    owner_kind: str | None
    index: int

    @property
    def duration_ms(self) -> int:
        return (self.event.end - self.event.start) * 10

    def issue(self, episode, kind, severity, detail, summary, direction=None):
        return Issue(episode, self.row, self.group.id, self.member.id if self.member else None,
                     kind, direction, severity, self.event.start * 10, detail, summary)


class _CheckRun(KillableRun):
    def __init__(self, callback: Callable[[], bool | None] | None):
        super().__init__()
        self.callback = callback

    def check_cancelled(self) -> None:
        if self.callback is not None and self.callback():
            raise CancelledError()
        super().check_cancelled()

    def run(self, cmd, **options):
        self.check_cancelled()
        result = super().run(cmd, **options)
        self.check_cancelled()
        return result


def _owned_lines(ass, report, doc, groups, *, include_untimed=False):
    for index, (event, owner) in enumerate(zip(ass.events, report.owners, strict=True)):
        location = groups.get(owner.get("group"))
        if location is None:
            continue
        member = doc.members.get(owner.get("member"))
        if event.is_dialogue or (include_untimed and member and member.source_kind != "Comment"
                                 and member.role != "comment" and event.end <= event.start):
            row, group = location
            yield _Line(event, row, group, member, owner.get("kind"), index)


def _display_chars(chars):
    displayed = []
    for char in chars:
        if not char.isprintable() or char.isspace() or unicodedata.category(char) in {"Co", "Mn", "Me"}:
            displayed.append(f"U+{ord(char):04X}")
        else:
            displayed.append(char)
    return "".join((" " if i and (part.startswith("U+") or displayed[i - 1].startswith("U+")) else "") + part
                   for i, part in enumerate(displayed))


def _font_issues(eid, direction, ass, lines, ffmpeg, runner, font_swap):
    export_gaps = font_swap.get("missing_glyphs", {})
    export_fallbacks = font_swap.get("fallback_glyphs", {})
    result = fontcheck.check_fonts(ass, ffmpeg=ffmpeg, runner=runner)
    if not result.ran:
        raise RenderCheckError(f"{eid} · {direction} · 字体检查没有运行：{result.error}")
    if result.ok and not (export_gaps or export_fallbacks):
        return []

    missing = {name.casefold() for name in result.missing}
    gaps = {name.casefold(): set(chars) for name, (chars, _) in result.gaps.items()}
    undrawable = {name.casefold(): set(chars) for name, (chars, _) in result.undrawable.items()}
    by_member = {}
    by_style = {}
    fallback_matches = {}
    labels = {"missing_font": "缺字体", "gaps": "缺字", "undrawable": "无法显示"}
    for line in lines:
        runner.check_cancelled()
        key = line.group.id, line.member.id if line.member is not None else None
        if fallback := export_fallbacks.get(line.index):
            # Generated fallback tags must not turn a style issue into a member issue.
            inline_font = fallback["inline_font"]
            for font, substitutions in fallback["fonts"].items():
                cause = ("member", *key) if inline_font else ("style", line.event.style, font.casefold())
                first, fonts, rows = fallback_matches.setdefault(cause, (line, {}, defaultdict(list)))
                if (line.row, line.event.start, line.index) < (first.row, first.event.start, first.index):
                    fallback_matches[cause] = line, fonts, rows
                fonts.setdefault(font, {}).update(substitutions)
                for char in substitutions:
                    if line.row not in rows[char]:
                        rows[char].append(line.row)
        else:
            inline_font = any(tag.name == "fn" for token in tokenize(line.event.text) for tag in token.tags)
        if result.ok and line.index not in export_gaps:
            continue
        line_gaps = {font.strip().lstrip("@"): chars for font, chars in export_gaps.get(line.index, {}).items()}
        known = {family.casefold(): chars for family, chars in line_gaps.items()}
        runs = list(fontcheck.font_runs(line.event, ass))
        # Keep gaps found in export cmaps even when the renderer supplies a system fallback.
        for family, chars in line_gaps.items():
            drawn = "".join(text for name, text in runs if name.casefold() == family.casefold())
            if remaining := "".join(char for char in chars if char not in drawn):
                runs.append((family, remaining))
        for family, text in runs:
            name = family.casefold()
            undrawn = undrawable.get(name, ())
            for kind, chars in (
                ("missing_font", text if name in missing else ""),
                ("gaps", "".join(ch for ch in text if ch in gaps.get(name, ())
                                 or (name not in missing and ch in known.get(name, "") and ch not in undrawn))),
                ("undrawable", "".join(ch for ch in text if ch in undrawn)),
            ):
                if not chars:
                    continue
                if not inline_font:
                    style_key = line.event.style, name, kind
                    _, matches = by_style.setdefault(style_key, (family, {}))
                    _, unique = matches.setdefault(line.index, (line, {}))
                    unique.update(dict.fromkeys(chars))
                else:
                    first, detail = by_member.setdefault(key, (line, {}))
                    if line.event.start < first.event.start:
                        by_member[key] = (line, detail)
                    fonts = detail.setdefault(kind, {})
                    fonts[family] = "".join(dict.fromkeys(fonts.get(family, "") + chars))

    issues = []
    for line, detail in by_member.values():
        summary = "；".join(
            labels[kind] + " " + "、".join(f"{family}「{_display_chars(chars)}」" for family, chars in fonts.items())
            for kind, fonts in detail.items()
        )
        issues.append(line.issue(eid, "missing_glyph", "error", detail, summary, direction))
    for (style, _name, problem), (font, matches) in by_style.items():
        ordered = sorted(matches.values(), key=lambda pair: (pair[0].row, pair[0].event.start, pair[0].index))
        first = ordered[0][0]
        chars = "".join(dict.fromkeys(char for _, unique in ordered for char in unique))
        detail = {"style": style, "font": font, "chars": chars, "line_count": len(ordered),
                  "rows": list(dict.fromkeys(line.row for line, _ in ordered))[:50],
                  "groups": list(dict.fromkeys(line.group.id for line, _ in ordered))[:50]}
        description = {"missing_font": "未安装", "gaps": "缺", "undrawable": "无法显示"}[problem]
        if problem != "missing_font":
            description += f"「{_display_chars(chars)}」"
        summary = f"样式 {style} 的字体 {font} {description}，共 {len(ordered)} 行"
        if 1 < len(detail["rows"]) <= 10:
            summary += f"（第 {'、'.join(map(str, detail['rows']))} 行）"
        issues.append(Issue(eid, first.row, first.group.id, None, "missing_glyph", direction, "error",
                            first.event.start * 10, detail, summary))
    for (scope, _, _), (line, fonts, rows) in fallback_matches.items():
        by_font_pair = defaultdict(list)
        for font, substitutions in fonts.items():
            for char, fallback in substitutions.items():
                by_font_pair[font, fallback].append(char)
        parts = []
        for (font, fallback), chars in by_font_pair.items():
            part = f"{font} 缺「{_display_chars(chars)}」，已用 {fallback} 补字"
            # Style-level issues gather several lines: say where each character is.
            where = sorted({row for char in chars for row in rows[char]})
            if scope == "style" and where != [line.row]:
                shown = "、".join(map(str, where[:10])) + ("等" if len(where) > 10 else "")
                part += f"（第 {shown} 行）"
            parts.append(part)
        summary = "；".join(parts)
        member = line.member.id if scope == "member" and line.member else None
        if scope == "style":
            summary = f"样式 {line.event.style} 的字体 {summary}"
        detail = {"fallback": fonts, "rows": {char: char_rows[:50] for char, char_rows in rows.items()}}
        issues.append(Issue(eid, line.row, line.group.id, member, "missing_glyph", direction, "warn",
                            line.event.start * 10, detail, summary))
    return issues


def _scroll_probe(line, ass):
    effect = line.event.effect
    if not is_scroll_effect(effect):
        return None
    name, *params = effect.split(";")
    horizontal = name.strip().lower() == "banner"
    index = 0 if horizontal else 2
    delay = _DELAY.match(params[index]) if len(params) > index else None
    if delay is None:
        return None
    event = line.event
    text = "".join(r"\N" if kind == "break" else raw
                   for kind, raw in layout_tokens(event.text, style_reset(ass, event.style)))
    return horizontal, max(1, int(delay[1])), (event.style, text)


def _scroll_issues(eid, direction, ass, lines, cache_path, ffmpeg, runner):
    scrolls = [(line, *probe) for line in lines if (probe := _scroll_probe(line, ass)) is not None]
    if not scrolls:
        return []

    probe = AssDocument()
    probe.styles = ass.styles
    probe.style_format = ass.style_format
    width, height = ass.playres
    probe.set_info("PlayResY", height)
    width *= 2
    pending = scrolls
    issues = []
    while pending:
        runner.check_cancelled()
        probe.set_info("PlayResX", width)
        with Measurer(probe, ffmpeg=ffmpeg, cache_path=cache_path, wrap_style=2, raster_scale=2, runner=runner) as measurer:
            boxes = measurer.text_boxes([item for _line, _horizontal, _delay, item in pending])
        retry = []
        for entry, box in zip(pending, boxes, strict=True):
            if box is None:
                continue
            line, horizontal, delay, _item = entry
            # Centred probes that touch the raster edge can have clipped ink.
            if horizontal and (box.x0 == 0 or box.x1 == width):
                retry.append(entry)
                continue
            extent = box.width if horizontal else box.height
            distance = line.duration_ms / delay
            if distance >= extent:
                continue
            missing = extent - distance
            chars = sum(not ch.isspace() for ch in VisibleText(line.event.text).text)
            count = math.ceil(chars * missing / extent)
            detail = {"effect": line.event.effect, "delay_ms_per_px": delay, "extent_px": extent,
                      "distance_px": distance, "missing_px": missing, "approx_chars": count}
            summary = f"滚动未播完，还差 {missing:.1f} 像素，约 {count} 字"
            issues.append(line.issue(eid, "scroll_unfinished", "error", detail, summary, direction))
        pending = retry
        width *= 2
    return issues


def _bad_combos(ass, lines):
    matches = defaultdict(list)
    for line in lines:
        event = line.event
        style = ass.style(event.style) or ass.style("Default")
        if style is not None and style.num("BorderStyle") == 3 and any(
            tag.name in KARAOKE_TAGS for token in tokenize(event.text) for tag in token.tags
        ):
            matches[style.name].append(line)
    return matches


def _frame_rate(episode, runner):
    video = (episode.data.get("media") or {}).get("video") or {}
    cached = fps_from_metadata(video.get("geometry") or {}) or fps_from_metadata(video)
    if cached is not None:
        return cached
    path = episode.video
    if path is not None and path.is_file():
        # Read only the first video stream's container metadata, without decoding frames.
        try:
            result = runner.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                 "-show_entries", "stream=avg_frame_rate,r_frame_rate", "-of", "json", str(path)],
                                check=True, timeout=5)
            streams = json.loads(result.stdout).get("streams", [])
            if streams and (probed := fps_from_metadata(streams[0])) is not None:
                return probed
        except (SubprocessError, OSError, ValueError):
            pass
    return _FALLBACK_FPS


def _timing_lines(lines, runner, *, include_untimed=False):
    for line in lines:
        runner.check_cancelled()
        if (line.owner_kind == "base" and line.group.kind != "song" and line.member is not None
                and line.member.role in _DIALOGUE_ROLES and (include_untimed or line.duration_ms > 0)):
            text = VisibleText(line.event.text).text
            if text.strip():
                yield line, text


def _timing_issues(episode, lines, kinds, settings, runner):
    lanes = defaultdict(list)
    grouped = {}
    for line, text in _timing_lines(lines, runner):
        lane = line.member.lane
        lanes[lane].append(line)
        limit = settings.cps_zh if lane == "translation" else settings.cps_ja
        if "reading_speed" in kinds and limit is not None:
            chars = sum(ch.isalnum() for ch in text)
            cps = chars * 1000 / line.duration_ms
            if cps > limit:
                detail = {"characters": chars, "duration_ms": line.duration_ms, "cps": cps, "limit_cps": limit}
                summary = f"读速 {cps:.1f} 字/秒，超过 {limit:g} 字/秒"
                _add_timing(grouped, (line.group.id, "reading_speed"), line, lane, detail, summary)
        if "short_duration" in kinds and line.duration_ms < settings.min_duration_ms:
            detail = {"duration_ms": line.duration_ms, "limit_ms": settings.min_duration_ms}
            summary = f"显示 {line.duration_ms} 毫秒，短于 {settings.min_duration_ms} 毫秒"
            _add_timing(grouped, (line.group.id, "short_duration"), line, lane, detail, summary)
    for (_, kind), (line, lane_values, summary) in grouped.items():
        yield line.issue(episode.id, kind, "warn", {"lanes": lane_values}, summary)
    if "flicker_gap" in kinds:
        yield from _flicker_issues(episode, lanes, settings, runner)


def _lane_pairs(lines, runner):
    previous = None
    for line in sorted(lines, key=lambda line: (line.event.start, line.row)):
        runner.check_cancelled()
        if previous is not None and previous.group.id != line.group.id:
            yield previous, line, (line.event.start - previous.event.end) * 10
        # A shorter overlapping line doesn't create a blank while the first is still on screen.
        if previous is None or line.event.end > previous.event.end:
            previous = line


def _flicker_issues(episode, lanes, settings, runner):
    if all(len(lines) < 2 for lines in lanes.values()):
        return
    fps = _frame_rate(episode, runner)
    limit_ms = settings.flicker_gap_frames * 1000 / fps
    gaps = {}
    for lane, lines in lanes.items():
        for previous, line, gap in _lane_pairs(lines, runner):
            if 0 < gap < limit_ms:
                key = previous.group.id, line.group.id
                first, _, values = gaps.setdefault(key, (line, previous, {}))
                if line.index < first.index:
                    gaps[key] = line, previous, values
                old_gap = values.get(lane, {}).get("gap_ms", gap)
                values[lane] = {"gap_ms": min(gap, old_gap)}

    for line, previous, values in gaps.values():
        gap = min(value["gap_ms"] for value in values.values())
        detail = {"gap_ms": gap, "limit_ms": float(limit_ms), "fps": str(fps), "lanes": values,
                  "previous_group": previous.group.id, "previous_row": previous.row}
        yield line.issue(episode.id, "flicker_gap", "warn", detail,
                         f"与第 {previous.row} 行间隔 {gap} 毫秒，少于 {settings.flicker_gap_frames} 帧")


def _add_timing(grouped, key, line, lane, detail, summary):
    _, values, _ = grouped.setdefault(key, (line, {}, summary))
    values.setdefault(lane, detail)


def _rect_values(rect):
    return [rect.x0, rect.y0, rect.x1, rect.y1]


def _frame_issue(eid, line, direction, geom, width, height, limit):
    exceeded = {}
    for endpoint, rect in (("start", geom.rect), ("end", geom.end)):
        if rect is not None:
            amount = max(-rect.x0, -rect.y0, rect.x1 - width, rect.y1 - height)
            if amount > limit:
                exceeded[endpoint] = {"box": _rect_values(rect), "outside_px": amount}
    if exceeded:
        distance = max(item["outside_px"] for item in exceeded.values())
        return line.issue(eid, "out_of_frame", "error", {"playres": [width, height], "positions": exceeded},
                          f"字幕出画，最多超出 {distance:.1f} 像素", direction)
    return None


def _size_issue(eid, line, direction, ass, dialogue_styles, settings):
    if line.member is None or line.member.role not in _DIALOGUE_ROLES:
        return None
    base = dialogue_styles.get(line.member.lane)
    style = ass.style(line.event.style) or ass.style("Default")
    if base is None or style is None or base.fontsize <= 0:
        return None
    size = default = style.fontsize
    shown = {}
    for token in tokenize(line.event.text):
        if token.kind == "text" and token.raw.strip():
            shown[size] = None
        for tag in token.tags:
            if tag.name == "r":
                size = default = (ass.style(tag.arg.strip()) or style).fontsize
            elif tag.name == "fs":
                value = tag.num()
                if value is not None and tag.arg.startswith(("+", "-")):
                    value = size * (1 + value / 10)
                size = value if value is not None and math.isfinite(value) and value > 0 else default
    hits = [size for size in shown
            if not settings.font_size_min_ratio <= size / base.fontsize <= settings.font_size_max_ratio]
    if hits:
        size = hits[0]
        ratio = size / base.fontsize
        detail = {"font_size": size, "dialogue_style": base.name, "dialogue_size": base.fontsize,
                  "ratio": ratio, "sizes": hits}
        return line.issue(eid, "font_size", "warn", detail,
                          f"字号 {size:g}，是同栏对白样式字号的 {ratio:.2f} 倍", direction)
    return None


def _overlap_size(a, b):
    return min(a.x1, b.x1) - max(a.x0, b.x0), min(a.y1, b.y1) - max(a.y0, b.y0)


def _pair_detail(other, time, width, height):
    return {"other_row": other.row, "other_group": other.group.id,
            "other_member": other.member.id if other.member else None,
            "overlap_ms": time, "width_px": width, "height_px": height}


def _imported_annotation_pair(a: _Line, b: _Line) -> bool:
    first, second = a.event, b.event
    if first.start != second.start or first.end != second.end or first.style == second.style:
        return False
    # Imported annotation styles belong to their own members. Generated
    # annotations use a style distinct from the member's base style.
    for line in (a, b):
        if line.owner_kind in _ANNOTATION_LABELS:
            if line.member is None or line.member.style != line.event.style:
                return False
    return (first.style.removesuffix(".Ruby").removesuffix(".Gloss")
            == second.style.removesuffix(".Ruby").removesuffix(".Gloss"))


def _pair_issues(eid, direction, lines, geoms, placements, kinds, settings, runner):
    by_index = {line.index: line for line in lines}
    ordered = sorted((line for line in lines if line.index in geoms and geoms[line.index].rect is not None),
                     key=lambda line: (line.event.start, line.row, line.index))
    actual = dict(geoms)
    pushes = {}
    for line in ordered:
        placement = placements.get(line.index)
        if line.owner_kind == "base" and placement is not None and placement.shift_px:
            geom = geoms[line.index]
            shift = placement.shift_px
            actual[line.index] = replace(geom, rect=geom.rect.moved(0, shift),
                                         end=geom.end.moved(0, shift) if geom.end is not None else None)
            pusher = by_index.get(placement.pushed_by)
            pushes[line.index] = {"pushed_by_row": pusher.row if pusher else None, "shift_px": shift}

    active = []
    overlapping = set()
    annotations = defaultdict(set)
    issues = {}
    for line in ordered:
        runner.check_cancelled()
        active = [prior for prior in active
                  if (prior.event.end - line.event.start) * 10 >= settings.overlap_ms]
        for prior in active:
            time = (min(prior.event.end, line.event.end) - line.event.start) * 10
            if time <= 0 or time < settings.overlap_ms:
                continue
            same_member = line.member is not None and line.member is prior.member
            if line.index in pushes:
                reported, other = line, prior
            elif prior.index in pushes:
                reported, other = prior, line
            else:
                if same_member or prior.group.id == line.group.id:
                    continue
                reported, other = line, prior
            annotation = _ANNOTATION_LABELS.get(other.owner_kind)
            if same_member and annotation:
                annotations[reported.index].add(other.owner_kind)
            if not same_member and _imported_annotation_pair(prior, line):
                continue
            width, height = _overlap_size(actual[prior.index].rect, actual[line.index].rect)
            if min(width, height) <= settings.overlap_px:
                continue
            overlapping.update((line.index, prior.index))
            if "overlap" not in kinds:
                continue
            push = pushes.get(reported.index, {})
            key = reported.row, other.row, other.owner_kind if annotation else None
            if key in issues and (not push or "pushed_by_row" in issues[key][1].detail):
                continue
            detail = _pair_detail(other, time, width, height) | push
            if other.group.id == reported.group.id:
                lane = other.member.lane if other.member else None
                target = "本行的" + (annotation or {"translation": "译文", "original": "原文"}.get(lane, "另一句"))
            else:
                target = f"第 {other.row} 行" + (f"的{annotation}" if annotation else "")
            summary = f"与{target}互压"
            if push:
                row = push["pushed_by_row"]
                summary = (f"被第 {row} 行推开后" if row is not None else "被推开后") + summary
            issues[key] = (reported.index, reported.issue(eid, "overlap", "error", detail, summary, direction))
        active.append(line)

    for line in ordered:
        runner.check_cancelled()
        if line.index not in pushes:
            continue
        push = pushes[line.index]
        row = push["pushed_by_row"]
        # A push of a few pixels leaves the furigana visibly in place; treat it like any other push.
        line_annotations = annotations.get(line.index)
        if line_annotations and abs(push["shift_px"]) > settings.overlap_px:
            if "overlap" in kinds:
                for kind, label in _ANNOTATION_LABELS.items():
                    key = line.row, line.row, ("separated", kind)
                    if kind not in line_annotations or key in issues:
                        continue
                    prefix = f"被第 {row} 行推开" if row is not None else "被推开"
                    detail = {**push, "annotation_kind": kind}
                    summary = f"{prefix}，和自己的{label}分开"
                    issues[key] = (line.index, line.issue(eid, "overlap", "error", detail, summary, direction))
            continue
        if "stack" not in kinds or line.index in overlapping or line.group.kind == "song":
            continue
        other = by_index.get(placements[line.index].pushed_by)
        if other is None or other.group.kind == "song":
            continue
        key = line.row, other.row, "stack"
        other_geom = geoms.get(other.index)
        if key in issues or other_geom is None or other_geom.rect is None:
            continue
        time = (min(line.event.end, other.event.end) - max(line.event.start, other.event.start)) * 10
        # Stack retains the existing threshold on the original ink overlap.
        width, height = _overlap_size(geoms[line.index].rect, other_geom.rect)
        if time >= settings.overlap_ms and min(width, height) > settings.overlap_px:
            detail = _pair_detail(other, time, width, height) | push
            summary = f"与第 {other.row} 行叠放"
            issues[key] = (line.index, line.issue(eid, "stack", "warn", detail, summary, direction))

    for _, issue in sorted(issues.values(), key=lambda item: (item[1].start, item[1].row, item[0])):
        yield issue


def _geometry_issues(episode, direction, ass, report, lines, kinds, settings, cache, ffmpeg, runner):
    dialogue_styles = {}
    if "font_size" in kinds:
        role_styles = MergeSettings().styles | (episode.settings().get("merge", {}).get("styles") or {})
        template = episode.project.template()
        fallback = ass.style("Default") or template.style("Default")
        for lane in ("translation", "original"):
            name = role_styles[f"{lane}/dialogue"]
            # Release ASS omits styles that this episode never uses.
            dialogue_styles[lane] = ass.style(name) or template.style(name) or fallback
    spatial = kinds & {"out_of_frame", "overlap", "stack"}
    pair_checks = kinds & {"overlap", "stack"}
    candidates, wrapping = [], set()
    for line in lines:
        runner.check_cancelled()
        if (line.duration_ms <= 0 or is_scroll_effect(line.event.effect)
                or not VisibleText(line.event.text).text.strip()):
            continue
        ordinary = line.group.kind != "song" and line.owner_kind == "base"
        if ordinary and "font_size" in kinds:
            if issue := _size_issue(episode.id, line, direction, ass, dialogue_styles, settings):
                yield issue
        if ordinary and "wrap" in kinds:
            wrapping.add(line.index)
        if line.index in wrapping or "out_of_frame" in spatial or pair_checks:
            candidates.append(line)
    if not candidates:
        return
    index = LayoutIndex(ass, report.owners, measure_cache=cache, ffmpeg=ffmpeg, runner=runner)
    try:
        geoms = index.ink_geometry([line.index for line in candidates], bounds=bool(spatial), wrap=wrapping,
                                   move_end="out_of_frame" in spatial)
        placements = place(build_collision_events(ass, index)) if pair_checks else {}
    finally:
        index.close()
    width, height = ass.playres
    for line in candidates:
        runner.check_cancelled()
        geom = geoms[line.index]
        if "out_of_frame" in spatial:
            if issue := _frame_issue(episode.id, line, direction, geom, width, height, settings.out_of_frame_px):
                yield issue
        if geom.widths:
            # A segment without a space cannot wrap in libass; it overflows instead (out_of_frame reports it).
            breakable = geom.breakable or [True] * len(geom.widths)
            estimate = sum(math.ceil(width / geom.available) if can_break else 1
                           for width, can_break in zip(geom.widths, breakable, strict=True))
            if estimate >= settings.wrap_lines:
                detail = {"estimated_lines": estimate, "segment_widths_px": geom.widths,
                          "available_width_px": geom.available}
                yield line.issue(episode.id, "wrap", "warn", detail, f"预计折为 {estimate} 行", direction)
    if pair_checks:
        yield from _pair_issues(episode.id, direction, lines, geoms, placements, pair_checks, settings, runner)


def _export_for_check(episode, direction, runner):
    try:
        return episode.build_export(zh_direction=direction, runner=runner)
    except RuntimeError as exc:
        raise RenderCheckError(f"{episode.id} · {direction} · 无法生成检查用字幕：{exc}") from exc


def check_episode(episode: Episode, *, directions: Iterable[str] = DIRECTIONS, kinds: Iterable[str] | None = None,
                  settings: RenderCheckSettings = RenderCheckSettings(), ffmpeg: str = "ffmpeg",
                  cancel: Callable[[], bool | None] | None = None) -> list[Issue]:
    """Check rendered events without editing the episode. Cancel can return true or raise CancelledError."""
    directions = tuple(dict.fromkeys(directions))
    selected = set(KINDS if kinds is None else kinds)
    if not directions or set(directions).difference(DIRECTIONS):
        raise ValueError("中文导出方向必须是 traditional 或 simplified")
    if unknown := selected.difference(KINDS):
        raise ValueError(f"未知的渲染检查项：{', '.join(sorted(unknown))}")
    runner = _CheckRun(cancel)
    runner.check_cancelled()
    if not selected or episode.document is None:
        return []

    episode = ReadOnlyEpisode.from_episode(episode)
    doc = episode.document
    groups = {group.id: (row, group) for row, group in enumerate(doc.groups, 1) if "hidden" not in group.flags}
    if not groups:
        return []

    issues = []
    styles = {}
    cache = episode.project.cache_dir / "render.sqlite3"
    for index, direction in enumerate(directions):
        runner.check_cancelled()
        ass, report = _export_for_check(episode, direction, runner)
        lines = list(_owned_lines(ass, report, doc, groups))
        if not lines:
            continue
        if "missing_glyph" in selected:
            issues.extend(_font_issues(episode.id, direction, ass, lines, ffmpeg, runner,
                                       report.font_swap))
        if "scroll_unfinished" in selected:
            try:
                issues.extend(_scroll_issues(episode.id, direction, ass, lines,
                                             cache, ffmpeg, runner))
            except RuntimeError as exc:
                raise RenderCheckError(f"{episode.id} · {direction} · 无法测量滚动文字：{exc}") from exc
        if "bad_combo" in selected:
            for style, matches in _bad_combos(ass, lines).items():
                first = min(matches, key=lambda line: (line.row, line.event.start))
                first_seen, counts = styles.setdefault(style, (first, Counter()))
                if (first.row, first.event.start) < (first_seen.row, first_seen.event.start):
                    first_seen = first
                matches_by_member = Counter((line.group.id, line.member.id if line.member else None) for line in matches)
                styles[style] = first_seen, counts | matches_by_member
        if index == 0 and selected & _TIMING_KINDS:
            issues.extend(_timing_issues(episode, lines, selected, settings, runner))
        if geometry := selected & _GEOMETRY_KINDS:
            try:
                issues.extend(_geometry_issues(episode, direction, ass, report, lines, geometry,
                                               settings, cache, ffmpeg, runner))
            except (RuntimeError, OSError, SubprocessError) as exc:
                raise RenderCheckError(f"{episode.id} · {direction} · 无法测量字幕布局：{exc}") from exc
        if selected <= _TIMING_KINDS:
            break

    for style, (line, counts) in styles.items():
        count = counts.total()
        detail = {"style": style, "line_count": count}
        issues.append(line.issue(episode.id, "bad_combo", "warn", detail,
                                 f"样式 {style} 的 BorderStyle 3 与卡拉 OK 标签并用，共 {count} 行"))
    runner.check_cancelled()
    return sorted(issues, key=lambda issue: (issue.row, issue.start, issue.kind, issue.direction or "", issue.member or ""))
