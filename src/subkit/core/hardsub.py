
"""Read-only burned-in text detection on presentation-timestamped video frames."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction
import math
import os
from pathlib import Path
import re
import struct
import zlib

import numpy as np
from scipy import ndimage

from ..ass.resample import is_scroll_effect
from ..ass.text import VisibleText, line_tag
from ..ass.timefmt import cs_to_ass
from ..config import Config
from ..proc import KillableRun
from .changeset import group_time_source, member_time_sources
from .layout_index import LayoutIndex, Rect

WIDTH, HEIGHT = 480, 270
Region = tuple[float, float, float, float]
FULL: Region = (0, 0, 1, 1)
DEFAULT_BAND: Region = (0, 0.8, 1, 1)
_BAND_WINDOWS = 6
_CROP_MARGIN = 8 / HEIGHT
_CONFIDENCE = {"high": 0, "medium": 1, "low": 2}
NOT_FOUND = "没找到"
_SHOWINFO = re.compile(rb"\[Parsed_showinfo_\d+ @ [^]]+\] (.+)")
_TIME_BASE = re.compile(rb"config in time_base:\s*(\d+/\d+)")
_FRAME_PTS = re.compile(rb"n:\s*(\d+)\s+pts:\s*(-?\d+)(?:\s|$)")


@dataclass(frozen=True)
class FrameWindow:
    """Frame numbers are local to this window. PTS are exact playback seconds."""

    frames: np.ndarray
    pts: tuple[Fraction, ...]


@dataclass(frozen=True)
class DetectionSettings:
    edge_threshold: int = 60
    brightness_threshold: int = 184
    change_threshold: float = 0.5
    text_threshold: float = 2.0   # text pixels per thousand
    scene_threshold: float = 25.0  # mean absolute whole-frame luma change
    bright_background: float = 180.0
    fade: str = "visible"
    dark_threshold: int = 95
    min_persistence: int = 6

    def __post_init__(self):
        if self.fade not in ("visible", "full"):
            raise ValueError("淡入淡出模式须为 visible 或 full")
        if self.min_persistence < 1:
            raise ValueError("文字状态至少须持续一帧")

@dataclass(frozen=True)
class TextEvent:
    kind: str
    frame: int
    previous_pts: Fraction
    pts: Fraction
    before: float
    after: float
    difference: float
    frame_change: float
    scene_cut: bool
    confidence: str
    reasons: tuple[str, ...]

    @property
    def ass_cs(self) -> int:
        return frame_to_ass_cs(self.previous_pts, self.pts)


@dataclass(frozen=True)
class GroupTiming:
    group: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class EdgeMatch:
    event: TextEvent | None
    reason: str = ""


@dataclass(frozen=True)
class TextSpan:
    start: Fraction
    end: Fraction
    top: float
    bottom: float


@dataclass(frozen=True)
class EventEvidence:
    event: TextEvent
    pts: tuple[Fraction, ...]
    frames: np.ndarray | None = None


def _read_pts(stderr: bytes) -> tuple[Fraction, ...]:
    time_base = None
    pts = []
    for line in stderr.splitlines():
        info = _SHOWINFO.search(line)
        if info is None:
            continue
        if clock := _TIME_BASE.match(info[1]):
            time_base = Fraction(clock[1].decode("ascii"))
        elif info[1].startswith(b"n:"):
            frame = _FRAME_PTS.match(info[1])
            if frame is None or time_base is None or int(frame[1]) != len(pts):
                raise ValueError("FFmpeg 的逐帧时间戳缺失或帧序号不连续")
            timestamp = int(frame[2]) * time_base
            if pts and timestamp < pts[-1]:
                raise ValueError("FFmpeg 的逐帧时间戳倒退")
            pts.append(timestamp)
    return tuple(pts)


def decode_window(video: Path, start_ms: int, end_ms: int, *,
                  ffmpeg: str = "ffmpeg", runner: KillableRun | None = None) -> FrameWindow:
    """Seek and decode [start_ms, end_ms) on the player timeline in one FFmpeg run."""
    if not 0 <= start_ms < end_ms:
        raise ValueError("解码窗口必须为非负且有时长")
    runner = runner if runner is not None else KillableRun()
    # Keep actual spacing (including VFR) and the video offset from container start.
    # Leave room for FFmpeg's seek/trim rounding, then slice against exact PTS.
    seek = max(0, start_ms - 250)
    stop = end_ms + 250
    result = runner.run([
        ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info",
        "-copyts", "-start_at_zero", "-ss", f"{seek / 1000:.3f}", "-i", str(video),
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-vf", f"trim=end={stop / 1000:.3f},scale={WIDTH}:{HEIGHT},format=gray,showinfo=checksum=0",
        "-fps_mode", "passthrough", "-f", "rawvideo", "-",
    ], timeout=60, check=True)
    count, remainder = divmod(len(result.stdout), WIDTH * HEIGHT)
    pts = _read_pts(result.stderr)
    if remainder or count != len(pts):
        raise ValueError(f"FFmpeg 图像与时间戳数量不符（{count} 帧，{len(pts)} 个时间戳）")
    frames = np.frombuffer(result.stdout, np.uint8).reshape(count, HEIGHT, WIDTH)
    start = bisect_left(pts, Fraction(start_ms, 1000))
    end = bisect_left(pts, Fraction(end_ms, 1000))
    # A source can carry two decoded pictures at the same presentation
    # instant. Only the last can have positive display duration.
    indices = [i for i in range(start, end) if i + 1 == end or pts[i] < pts[i + 1]]
    if len(indices) == end - start:
        return FrameWindow(frames[start:end], pts[start:end])
    return FrameWindow(frames[indices], tuple(pts[i] for i in indices))


def frame_to_ass_cs(previous_pts: Fraction | None, pts: Fraction) -> int:
    """Quantize the first included (start) or excluded (end) frame to ASS cs.

    Pass None for previous_pts only at the actual first frame of the video.
    """
    cs = int(pts * 100 // 1)
    if cs < 0 or (previous_pts is not None and Fraction(cs, 100) <= previous_pts):
        raise ValueError("ASS 的百分秒精度无法把边界放在这两帧之间")
    return cs


def analysis_windows(groups: Iterable[GroupTiming], *, padding_ms: int = 2000,
                     max_window_ms: int = 12000) -> list[tuple[int, int]]:
    """Combine overlapping edge neighborhoods up to a bounded decode length."""
    intervals = sorted({(max(0, edge - padding_ms), edge + padding_ms)
                        for group in groups for edge in (group.start_ms, group.end_ms)})
    windows: list[tuple[int, int]] = []
    for start, end in intervals:
        if windows and start <= windows[-1][1] and end - windows[-1][0] <= max_window_ms:
            windows[-1] = (windows[-1][0], max(end, windows[-1][1]))
        else:
            windows.append((start, end))
    return windows


def crop_frames(frames: np.ndarray, region: Region) -> np.ndarray:
    """Crop grayscale frames to a normalized (left, top, right, bottom) rectangle."""
    x0, y0, x1, y1 = region
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise ValueError("检测区域须为画面内的归一化矩形")
    h, w = frames.shape[-2:]
    left, right = round(w * x0), round(w * x1)
    top, bottom = round(h * y0), round(h * y1)
    if right - left < 2 or bottom - top < 2:
        raise ValueError("检测区域至少需要 2×2 像素")
    return frames[..., top:bottom, left:right]


def _outlined_pixels(frame: np.ndarray, settings: DetectionSettings) -> np.ndarray:
    local_dark = ndimage.minimum_filter(frame, size=5, mode="nearest")
    return (frame > settings.brightness_threshold) & (local_dark <= settings.dark_threshold) & (
        np.subtract(frame, local_dark, dtype=np.int16) > settings.edge_threshold)


def _text_mask(outlined: np.ndarray) -> np.ndarray:
    """Keep the bright interiors of outlined glyphs that share a baseline."""
    _, width = outlined.shape
    mask = np.zeros_like(outlined)
    labels, _ = ndimage.label(outlined, structure=np.ones((3, 3), dtype=bool))
    glyphs = []
    for label, (rows, cols) in enumerate(ndimage.find_objects(labels), 1):
        h, w = rows.stop - rows.start, cols.stop - cols.start
        if not (3 <= h <= 24 and 2 <= w <= 26 and w <= h * 2):
            continue
        component = labels[rows, cols] == label
        count = int(component.sum())
        if count >= 5:
            glyphs.append((rows, cols, component, count))

    # Find compact rows of glyphs, then group adjacent rows into a text block.
    # A second line can be left aligned within the overall centred block.
    remaining = glyphs
    lines = []
    while len(remaining) >= 3 and len(lines) < 2:
        candidates = ([glyph for glyph in remaining if baseline - 4 <= glyph[0].stop <= baseline]
                      for baseline in sorted({rows.stop for rows, _, _, _ in remaining}))
        line = max(candidates, key=lambda row: sum(glyph[3] for glyph in row))
        if len(line) < 3:
            break
        left = min(cols.start for _, cols, _, _ in line)
        right = max(cols.stop for _, cols, _, _ in line)
        top = min(rows.start for rows, _, _, _ in line)
        bottom = max(rows.stop for rows, _, _, _ in line)
        remaining = [glyph for glyph in remaining if not top < glyph[0].stop <= bottom]
        if right - left >= max(14, width * 0.03):
            lines.append((top, bottom, left, right, line))

    def centred(block):
        left = min(row[2] for row in block)
        right = max(row[3] for row in block)
        return abs((left + right) / 2 - width / 2) <= width * 0.12 and (
            left >= width * 0.06 or right <= width * 0.94)

    if (len(lines) == 2 and max(line[1] for line in lines) - min(line[0] for line in lines) <= 40
            and centred(lines)):
        block = lines
    else:
        block = [line for line in lines if centred([line])][:1]
    for _, _, _, _, line in block:
        for rows, cols, component, _ in line:
            mask[rows, cols] |= component
    return mask


def learn_band(windows: Iterable[FrameWindow], *,
               settings: DetectionSettings = DetectionSettings()) -> Region:
    """Find a recurring bright-edge row concentration within the bottom 30%."""
    profiles = []
    for window in windows:
        if len(window.pts) < 2:
            continue
        band = crop_frames(window.frames, (0, 0.7, 1, 1))
        mask = np.array([_text_mask(_outlined_pixels(frame, settings)) for frame in band])
        profile = mask.mean(axis=(0, 2)) * 1000
        baseline = float(np.median(profile))
        excess = np.maximum(profile - baseline, 0)
        peak = float(excess.max())
        if peak > settings.text_threshold:
            profiles.append(excess / peak)
    if not profiles:
        return DEFAULT_BAND
    profile = np.convolve(np.mean(profiles, axis=0), np.ones(3) / 3, mode="same")
    peak_row = int(profile.argmax())
    level = max(0.15, profile[peak_row] * 0.35)
    if profile[peak_row] <= level:
        return DEFAULT_BAND
    top = peak_row
    bottom = peak_row + 1
    while top > 0 and profile[top - 1] > level:
        top -= 1
    while bottom < len(profile) and profile[bottom] > level:
        bottom += 1
    if not 3 <= bottom - top <= len(profile) // 2:
        return DEFAULT_BAND
    # Keep a few rows of surrounding background for the detector and evidence.
    offset = round(HEIGHT * 0.7)
    return 0, max(0, offset + top - 24) / HEIGHT, 1, min(HEIGHT, offset + bottom + 12) / HEIGHT


def _fade_edges(amount, added, removed, threshold, mode):
    """Return the chosen edge for each short, monotonic, mostly nested mask ramp."""
    directions = np.sign(np.diff(amount))
    changes = added + removed
    # A moving word replaces pixels; a fade mostly adds or mostly removes them.
    nested = np.minimum(added, removed) <= changes * 0.2
    directions[~nested] = 0
    start = 0
    while start < len(directions):
        direction = directions[start]
        stop = start + 1
        if direction:
            while stop < len(directions) and directions[stop] == direction:
                stop += 1
            before, after = amount[start], amount[stop]
            if 2 <= stop - start <= 8 and min(before, after) <= threshold < max(before, after):
                visible = amount[start + 1:stop + 1] > threshold
                if direction > 0:
                    edge = stop if mode == "full" else start + 1 + int(np.argmax(visible))
                    yield range(start + 1, stop + 1), edge, "appear"
                else:
                    edge = start + 1 if mode == "full" else start + 1 + int(np.argmax(~visible))
                    yield range(start + 1, stop + 1), edge, "disappear"
        start = stop


def detect_events(window: FrameWindow, region: Region = DEFAULT_BAND, *,
                  settings: DetectionSettings = DetectionSettings()) -> list[TextEvent]:
    """Classify changes between adjacent frames in a band, full frame or rectangle."""
    return _detect_window(window, region, settings)[0]


def _detect_window(window: FrameWindow, region: Region, settings: DetectionSettings
                   ) -> tuple[list[TextEvent], list[TextSpan]]:
    cropped = crop_frames(window.frames, region)
    if len(window.pts) < 2:
        return [], []
    outlined = [_outlined_pixels(frame, settings) for frame in cropped]
    masks = np.array([_text_mask(frame) for frame in outlined])
    amount = np.count_nonzero(masks, axis=(1, 2)) * (1000 / masks[0].size)
    # Cap the density denominator at the default band's area, so padding
    # or a full-frame region does not raise the minimum pixel count.
    threshold = settings.text_threshold * min(1, HEIGHT * WIDTH / 5 / masks[0].size)
    present = amount > threshold
    masks[~present] = False
    count = np.count_nonzero(masks, axis=(1, 2))
    differences = np.count_nonzero(masks[1:] ^ masks[:-1], axis=(1, 2))
    union = (count[1:] + count[:-1] + differences) // 2
    fade_edges = list(_fade_edges(amount, union - count[:-1], union - count[1:], threshold, "full"))

    expanded = ndimage.maximum_filter(masks, size=(1, 3, 3))

    def distance(a, b):
        # Compression and changing backgrounds can shift a glyph's bright
        # pixels by one pixel. Only compare the retained glyph masks.
        unmatched = np.count_nonzero(masks[a] & ~expanded[b]) + np.count_nonzero(masks[b] & ~expanded[a])
        return float(unmatched / max(1, count[a] + count[b]))

    def still_visible(a, b):
        # A busy background can cause the spatial fit to lose part of the
        # line. Check whether the selected glyphs persist at their positions.
        return (count[a] > 0 and np.count_nonzero(masks[a] & ndimage.maximum_filter(outlined[b], size=3))
                >= count[a] * 0.82)

    def same_state(a, b):
        return present[a] == present[b] and distance(a, b) <= settings.change_threshold

    events = []
    states = []
    stable = pending = None
    for frame in range(len(masks)):
        if stable is not None and same_state(stable, frame):
            pending = None
            continue
        if pending is None or not same_state(pending, frame):
            pending = frame
        if frame - pending + 1 < settings.min_persistence:
            continue
        previous = stable
        edge = stable = pending
        pending = None
        if previous is None:
            states.append(edge)
            continue
        visible_edge = edge
        if present[previous] and present[edge]:
            kind = "change"
        else:
            kind = "appear" if present[edge] else "disappear"
        reasons = []
        fade = next((full for ramp, full, ramp_kind in fade_edges
                     if edge in ramp and kind == ramp_kind), None)
        if fade is not None:
            reasons.append("淡入淡出")
            if settings.fade == "full":
                edge = fade
        index = edge - 1
        ratio = distance(index, edge)
        if kind == "change" and (not (present[index] and present[edge]) or ratio <= settings.change_threshold):
            continue
        if fade is None and (still_visible(index, edge) or still_visible(edge, index)):
            continue
        before, after = float(amount[index]), float(amount[edge])
        frame_change = float(np.abs(np.subtract(
            window.frames[index], window.frames[edge], dtype=np.int16)).mean())
        scene_cut = frame_change >= settings.scene_threshold
        if min(cropped[index].mean(), cropped[edge].mean()) >= settings.bright_background:
            reasons.append("背景太亮")
        if kind == "change" and ratio < settings.change_threshold + 0.1:
            reasons.append("差异接近阈值")
        confidence = "low" if reasons else "medium" if scene_cut or kind == "change" else "high"
        if scene_cut:
            reasons.append("同帧镜头切换")
        if kind == "change":
            reasons.append("前后均有文字")
        if not reasons:
            reasons.append("文字出现" if kind == "appear" else "文字消失")
        events.append(TextEvent(kind, edge, window.pts[index], window.pts[edge],
                                before, after, ratio, frame_change, scene_cut, confidence, tuple(reasons)))
        states.append(visible_edge)

    spans = []
    offset = round(region[1] * HEIGHT)
    for start, end in zip(states, [*states[1:], len(masks) - 1]):
        if start < end and present[start]:
            rows = np.flatnonzero(masks[start].any(axis=1))
            spans.append(TextSpan(window.pts[start], window.pts[end],
                                  (offset + rows[0]) / HEIGHT, (offset + rows[-1] + 1) / HEIGHT))
    return events, spans


def pair_edges(groups: Iterable[GroupTiming], events: Iterable[TextEvent], *,
               max_distance_ms: int = 1000,
               coverage: Sequence[tuple[Fraction, Fraction]] | None = None,
               ) -> dict[tuple[str, str], EdgeMatch]:
    """Prefer stronger compatible events within range, keeping voice cuts inside one subtitle."""
    groups = sorted(groups, key=lambda group: (group.start_ms, group.end_ms))
    events = sorted(events, key=lambda event: event.pts)
    limit = Fraction(max_distance_ms, 1000)
    matches = {}
    for edge, kind in (("start", "appear"), ("end", "disappear")):
        eligible = [event for event in events if event.kind in (kind, "change")]
        times = [event.pts for event in eligible]
        for group in groups:
            current = Fraction(group.start_ms if edge == "start" else group.end_ms, 1000)
            lo = bisect_left(times, current - limit)
            hi = bisect_right(times, current + limit)
            event = min(eligible[lo:hi], default=None,
                        key=lambda item: (_CONFIDENCE[item.confidence], abs(item.pts - current)))
            if event is not None:
                matches[group.group, edge] = EdgeMatch(event)
            else:
                matches[group.group, edge] = EdgeMatch(None, NOT_FOUND)

    # A continuous hard subtitle can contain several translated lines. Its
    # start and end must already be the nearest compatible matches. A weak
    # replacement at a cut can be the changing background behind the same text.
    starts, ends = {}, {}
    for group in groups:
        for edge, by_time in (("start", starts), ("end", ends)):
            event = matches[group.group, edge].event
            if event is not None:
                by_time.setdefault(event.pts, []).append(group)
    transitions = [event for event in events if not (
        event.kind == "change" and event.scene_cut and event.confidence == "low")]
    for left, right in zip(transitions, transitions[1:]):
        if (left.kind == "disappear" or right.kind == "appear"
                or (coverage is not None and not any(
                    lo <= left.pts < right.pts <= hi for lo, hi in coverage))):
            continue
        first = min(starts.get(left.pts, ()), default=None,
                    key=lambda group: abs(Fraction(group.start_ms, 1000) - left.pts))
        last = min(ends.get(right.pts, ()), default=None,
                   key=lambda group: abs(Fraction(group.end_ms, 1000) - right.pts))
        if first is None or last is None or first.group == last.group:
            continue
        first_end, last_start = Fraction(first.end_ms, 1000), Fraction(last.start_ms, 1000)
        if not (first.start_ms < last.start_ms and first.end_ms < last.end_ms
                and left.pts < min(first_end, last_start) <= max(first_end, last_start) < right.pts):
            continue
        inside = EdgeMatch(None, "同一硬字幕内的切分点")
        matches[first.group, "end"] = matches[last.group, "start"] = inside
        for group in groups:
            if first.end_ms <= group.start_ms <= group.end_ms <= last.start_ms:
                matches[group.group, "start"] = matches[group.group, "end"] = inside
    return matches


def ffmpeg_path(root, season):
    config = Config.load(root)
    path = os.environ.get("SUBKIT_FFMPEG") or config.section("tools", season)["ffmpeg"]
    return str(config.path(path)) if Path(path).name != path else path


def visible_sign(doc, group) -> bool:
    return group.kind == "sign" and "hidden" not in group.flags and bool(doc.group_langs(group))


def _merge_ranges(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def scan_windows(video: Path, groups: Sequence[GroupTiming], *, region: Region | None = None,
                 settings: DetectionSettings = DetectionSettings(), crop_confidences: Iterable[str] = (),
                 ffmpeg: str = "ffmpeg", runner: KillableRun
                 ) -> tuple[dict[Fraction, EventEvidence], list[tuple[Fraction, Fraction]], list[TextSpan], Region]:
    """Decode each bounded window once, retaining only times and nearby requested crops."""
    windows = analysis_windows(groups)
    region = region if region is not None or windows else DEFAULT_BAND

    def decode(index):
        runner.check_cancelled()
        return decode_window(video, *windows[index], ffmpeg=ffmpeg, runner=runner)

    training = {}
    if region is None:
        indices = np.linspace(0, len(windows) - 1, min(_BAND_WINDOWS, len(windows)), dtype=int)
        training = {int(i): decode(int(i)) for i in indices}
        region = learn_band(training.values())
    left, top, right, bottom = region
    # Keep a little surrounding context when the selected band or rectangle is cropped.
    sample_region = (left, max(0, top - _CROP_MARGIN), right, min(1, bottom + _CROP_MARGIN))
    group_edges = sorted({Fraction(edge, 1000) for group in groups for edge in (group.start_ms, group.end_ms)})
    events, margins = {}, {}
    coverage = []
    spans_by_band = defaultdict(list)
    for index in range(len(windows)):
        window = training.pop(index) if index in training else decode(index)
        if not window.pts:
            continue
        lo, hi = window.pts[0], window.pts[-1]
        coverage.append((lo, hi))
        detected, spans = _detect_window(window, region, settings)
        for span in spans:
            spans_by_band[span.top, span.bottom].append((span.start, span.end))
        for event in detected:
            margin = min(event.pts - lo, hi - event.pts)
            if margin <= margins.get(event.pts, -1):
                continue
            frames = None
            edge_index = bisect_left(group_edges, event.pts - 1)
            if (event.confidence in crop_confidences and edge_index < len(group_edges)
                    and group_edges[edge_index] <= event.pts + 1):
                if region == FULL:
                    # Full-frame search can still show a small crop of the changed text.
                    bands = [span for span in spans if span.start <= event.previous_pts < span.end
                             or span.start <= event.pts < span.end]
                    region_for_pair = (0, max(0, min((b.top for b in bands), default=0) - _CROP_MARGIN),
                                       1, min(1, max((b.bottom for b in bands), default=1) + _CROP_MARGIN))
                else:
                    region_for_pair = sample_region
                frames = crop_frames(window.frames[event.frame - 1:event.frame + 1], region_for_pair).copy()
            margins[event.pts] = margin
            events[event.pts] = EventEvidence(event, window.pts, frames)
    spans = [TextSpan(start, end, top, bottom)
             for (top, bottom), ranges in spans_by_band.items() for start, end in _merge_ranges(ranges)]
    return events, _merge_ranges(coverage), sorted(spans, key=lambda span: span.start), region


def _edge_reason(edge, current, ass_cs, proof):
    event = proof.event
    # Compare against the time actually written to ASS, then count decoded frame boundaries.
    saved = Fraction((current + 5) // 10, 100)
    action = {"appear": "出现", "disappear": "消失", "change": "换句"}[event.kind]
    delta = event.frame - bisect_left(proof.pts, saved)
    if not proof.pts[0] <= saved <= proof.pts[-1]:
        relative = f"我们的{'开始' if edge == 'start' else '结束'}相差 {abs(float(event.pts - saved)):.3f} 秒"
    elif delta:
        relative = f"我们{'早' if delta > 0 else '晚'} {abs(delta)} 帧"
    else:
        relative = "现有时间落在同一帧"
    time = cs_to_ass(ass_cs)
    if time.startswith("0:"):
        time = time[2:]
        if time.startswith("0"):
            time = time[1:]
    return f"片中文字在 {time} {action}，{relative}（{'，'.join(event.reasons)}）"


def _png_chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _write_crops(directory, episode, row, edge, proof):
    directory.mkdir(parents=True, exist_ok=True)
    episode = re.sub(r"[^\w.-]", "_", episode)
    paths = {}
    for phase, index, pixels in zip(("before", "after"), (proof.event.frame - 1, proof.event.frame),
                                    proof.frames, strict=True):
        upscaled = pixels.repeat(2, axis=0).repeat(2, axis=1)
        height, width = upscaled.shape

        # 8-bit grayscale PNG, with an unfiltered scanline for each row.
        header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
        scanlines = b"".join(b"\0" + line.tobytes() for line in upscaled)
        name = f"{episode}-row{row}-{edge}-frame{index:04}-{phase}.png"
        path = directory / name
        with path.open("xb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", header)
                         + _png_chunk(b"IDAT", zlib.compress(scanlines)) + _png_chunk(b"IEND", b""))
        paths[phase] = str(path)
    return paths


def _sign_changes(episode, rows, evidence, coverage, *, skip_hand_set, images):
    doc = episode.document
    timings = [timing for timing, _ in rows]
    matches = pair_edges(timings, (proof.event for proof in evidence.values()), coverage=coverage)
    contenders = defaultdict(list)
    for timing, location in rows:
        identity = timing.group
        _, group = location
        protected = {edge for member in doc.members_of(group) if member.role != "comment"
                     for edge, source in member_time_sources(member).items() if source in ("manual", "adopted")}
        for edge, current in (("start", timing.start_ms), ("end", timing.end_ms)):
            if event := matches[identity, edge].event:
                contenders[edge, event.pts].append((abs(event.pts - Fraction(current, 1000)), location[0]))
            if skip_hand_set and edge in protected:
                matches[identity, edge] = EdgeMatch(None, "")

    winners = {key: min(choices)[1] for key, choices in contenders.items()}
    changes, notes, not_found = [], [], 0
    for timing, (row, group) in rows:
        required = {"episode": episode.id, "row": row, "group": group.id}

        def note(edge, reason):
            notes.append({"kind": "info", **required, "edge": edge, "reason": reason})

        values, expect, reasons, proofs, confidences = {}, {}, [], {}, []
        for edge, current in (("start", timing.start_ms), ("end", timing.end_ms)):
            match = matches[group.id, edge]
            event = match.event
            if event is None:
                # Edges without nearby text are only counted in the summary.
                if match.reason == NOT_FOUND:
                    not_found += 1
                elif match.reason:
                    note(edge, match.reason)
                continue
            winner = winners[edge, event.pts]
            if winner != row:
                note(edge, f"与第 {winner} 行共用同一条片中文字")
                continue
            ass_cs = event.ass_cs
            proof = evidence[event.pts]
            saved = (current + 5) // 10
            # Skip a change that would show or hide the subtitle on the same decoded frame.
            if ass_cs == saved or bisect_left(proof.pts, Fraction(saved, 100)) == event.frame:
                continue
            values[edge] = ass_cs * 10
            expect.update({edge: current, f"{edge}_src": group_time_source(doc, group, edge)})
            reasons.append(_edge_reason(edge, current, ass_cs, proof))
            confidence = event.confidence
            if confidence == "high" and abs(event.pts * 1000 - current) > 500:
                confidence = "medium"
                reasons[-1] += "，与现有时间相差超过 0.5 秒"
            confidences.append(confidence)
            if images is not None and confidence == "low":
                proofs[edge] = proof
        if not values:
            continue
        # A group edit sets each visible member. Avoid crossing the other edge
        # of any member, which would also shift the unspecified edge in Editor.
        members = doc.members_of(group)
        if any(values.get("start", member.start) >= values.get("end", member.end)
               for member in members if member.role != "comment"):
            for edge in values:
                note(edge, "建议会让组内字幕的开始不早于结束，请手动复核")
            continue
        if any((edge == "start" and any(m.role == "comment" and m.start < value for m in members))
               or (edge == "end" and any(m.role == "comment" and m.end > value for m in members))
               for edge, value in values.items()):
            for edge in values:
                note(edge, "组内注释占用时间边界，请手动复核")
            continue
        change = {"id": f"signs-{episode.id}-{row}", **required, "expect": expect, "set": values,
                  "reason": "；".join(reasons), "confidence": max(confidences, key=_CONFIDENCE.__getitem__)}
        if proofs:
            change["images"] = {edge: _write_crops(images, episode.id, row, edge, proof)
                                for edge, proof in proofs.items()}
        changes.append(change)
    return changes, notes, not_found


def _box_values(box):
    return (box.x0, box.y0, box.x1, box.y1)


def _box_overlaps(event, geometry, start, end, top, bottom):
    box = geometry.rect
    if box is None:
        return
    if geometry.end is None:
        if box.y0 < bottom and top < box.y1:
            yield start, end, box
        return

    # The layout probe measures both endpoints of \move. Clip the overlap
    # to when the interpolated box intersects the band, including the holds.
    first, last = event.start / 100, event.end / 100
    tag = line_tag(event.text, "move")
    times = (tag.float_args() or [])[4:6]
    if len(times) == 2 and all(math.isfinite(value) for value in times) and times[0] < times[1]:
        move_start, move_end = (first + value / 1000 for value in times)
    else:
        move_start, move_end = first, last
    start, end = float(start), float(end)
    cuts = [start, *(t for t in (move_start, move_end) if start < t < end), end]
    pairs = tuple(zip(_box_values(box), _box_values(geometry.end), strict=True))

    def at(time):
        ratio = min(1, max(0, (time - move_start) / (move_end - move_start)))
        return Rect(*(a + (b - a) * ratio for a, b in pairs))

    for left, right in zip(cuts, cuts[1:]):
        a, b = at(left), at(right)
        lo, hi = left, right
        for before, after in ((bottom - a.y0, bottom - b.y0), (a.y1 - top, b.y1 - top)):
            if (before > 0) != (after > 0):
                crossing = left + (right - left) * before / (before - after)
                if before <= 0:
                    lo = max(lo, crossing)
                else:
                    hi = min(hi, crossing)
            elif before <= 0:
                break
        else:
            if lo < hi:
                yield lo, hi, at((lo + hi) / 2)


def _overlap_notes(episode, spans, *, ffmpeg, runner):
    groups = {group.id: row for row, group in enumerate(episode.document.groups, 1)
              if group.kind != "sign" and "hidden" not in group.flags}
    if not spans or not groups:
        return []
    ass, report = episode.build_export(runner=runner, measure_cache=None)
    candidates = {}
    for index, (event, owner) in enumerate(zip(ass.events, report.owners, strict=True)):
        if (owner.get("group") not in groups or not event.is_dialogue or event.start >= event.end
                or is_scroll_effect(event.effect) or not VisibleText(event.text).text.strip()):
            continue
        start, end = Fraction(event.start, 100), Fraction(event.end, 100)
        overlaps = [(max(start, span.start), min(end, span.end), span.top, span.bottom)
                    for span in spans if span.start < end and start < span.end]
        if overlaps:
            candidates[index] = overlaps
    if not candidates:
        return []
    layout = LayoutIndex(ass, report.owners, ffmpeg=ffmpeg, runner=runner)
    try:
        geometry = layout.ink_geometry(list(candidates), bounds=True, wrap=set(), move_end=True)
    finally:
        layout.close()
    notes = []
    _, height = ass.playres
    for index, overlaps in candidates.items():
        event = ass.events[index]
        owner = report.owners[index]
        gid = owner["group"]
        for start, end, top, bottom in overlaps:
            y0, y1 = top * height, bottom * height
            for lo, hi, box in _box_overlaps(event, geometry[index], start, end, y0, y1):
                notes.append({"kind": "hardsub_overlap", "episode": episode.id, "row": groups[gid],
                              "group": gid, "member": owner.get("member"),
                              "start": round(float(lo * 1000), 3), "end": round(float(hi * 1000), 3),
                              "band": [round(y0, 3), round(y1, 3)],
                              "box": list(_box_values(box)), "playres": list(ass.playres),
                              "reason": "字幕与检测到的片中文字在同一时间占用相同高度"})
    return sorted(notes, key=lambda note: (note["row"], note["start"], note["end"]))


def suggest_signs(episode, group_ids: Sequence[str], *, region: Region | None = None,
                  settings: DetectionSettings = DetectionSettings(), skip_hand_set: bool = False,
                  images: Path | None = None, ffmpeg: str = "ffmpeg", runner: KillableRun
                  ) -> tuple[list[dict], list[dict], int]:
    """Return changeset entries, info rows and the number of edges without nearby text."""
    doc = episode.document
    if doc is None:
        raise ValueError(f"{episode.id} 没有已保存的文档")
    selected = set(group_ids)
    for gid in selected:
        try:
            group = doc.group(gid)
        except KeyError as exc:
            raise ValueError(f"找不到字幕组：{gid}") from exc
        if group.kind != "sign":
            raise ValueError(f"不是画面字组：{gid}")
    rows = [(GroupTiming(group.id, *doc.group_time(group)), (row, group))
            for row, group in enumerate(doc.groups, 1)
            if visible_sign(doc, group) and (not selected or group.id in selected)]
    if not rows:
        return [], [], 0
    video = episode.video
    if video is None or not video.is_file():
        raise ValueError(f"{episode.id} 的视频不存在：{video}")
    evidence, coverage, spans, _ = scan_windows(video, [timing for timing, _ in rows], region=region,
                                                settings=settings, ffmpeg=ffmpeg, runner=runner,
                                                crop_confidences=("low",) if images is not None else ())
    changes, notes, not_found = _sign_changes(episode, rows, evidence, coverage,
                                              skip_hand_set=skip_hand_set, images=images)
    notes.extend(_overlap_notes(episode, spans, ffmpeg=ffmpeg, runner=runner))
    return changes, notes, not_found
