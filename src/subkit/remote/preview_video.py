"""Timestamp-preserving tablet preview copies. Source media is always read-only."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Callable, Literal

from .. import proc
from ..model.serialize import write_json_atomic


@dataclass(frozen=True)
class PreviewVideoOptions:
    mode: Literal["auto", "nvenc", "cpu"] = "auto"
    size: Literal["1080p", "720p"] = "1080p"
    audio_track: int | None = None  # Stored 1-based mpv audio id, like Episode.media.

    def __post_init__(self):
        if self.mode not in ("auto", "nvenc", "cpu") or self.size not in ("1080p", "720p"):
            raise ValueError("Invalid preview mode or size")
        if self.audio_track is not None and (type(self.audio_track) is not int or self.audio_track < 1):
            raise ValueError("audio_track must be a positive mpv audio id")


@dataclass(frozen=True)
class AlignmentResult:
    ok: bool
    max_error_ms: float
    checked_points: int
    reason: str = ""


@dataclass(frozen=True)
class PreviewVideoResult:
    path: Path
    sidecar: Path
    encoder: str
    estimated_size: int
    actual_size: int
    elapsed_seconds: float
    duration: float
    frame_count: int | None
    verification: AlignmentResult


class AlignmentError(ValueError):
    def __init__(self, verification: AlignmentResult):
        self.verification = verification
        super().__init__(verification.reason)


def _probe(path: Path, runner: proc.KillableRun) -> dict:
    result = runner.run(["ffprobe", "-v", "error", "-show_streams", "-show_format",
                         "-of", "json", str(path)], check=True, timeout=30)
    return json.loads(result.stdout)


def _video(info: dict) -> dict:
    return next(s for s in info["streams"] if s["codec_type"] == "video")


def _duration(info: dict, video: dict) -> float:
    start = float(video.get("start_time", 0))
    return float(video.get("duration") or max(0, float(info["format"]["duration"]) - start))


def _frame_count(video: dict) -> int | None:
    value = video.get("nb_frames") or video.get("tags", {}).get("NUMBER_OF_FRAMES")
    return int(value) if value and str(value).isdigit() else None


def nvenc_available(runner: proc.KillableRun | None = None) -> bool:
    """An advertised encoder can still fail when no usable NVIDIA device exists."""
    runner = runner or proc.KillableRun()
    encoders = runner.run(["ffmpeg", "-hide_banner", "-encoders"], check=True, timeout=15)
    if b"h264_nvenc" not in encoders.stdout:
        return False
    result = runner.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=320x180",
                         "-frames:v", "1", "-c:v", "h264_nvenc", "-f", "null", "-"], timeout=20)
    return result.returncode == 0


def is_stale(sidecar: Path, source: Path, options: PreviewVideoOptions = PreviewVideoOptions()) -> bool:
    try:
        data = json.loads(Path(sidecar).read_text(encoding="utf-8"))
        stat = Path(source).stat()
        output_stat = Path(sidecar).with_suffix(".mp4").stat()
        return not (data["source_size"] == stat.st_size and data["source_mtime_ns"] == stat.st_mtime_ns
                    and data["options"] == asdict(options) and data["verification"]["ok"]
                    and data["output_size"] == output_stat.st_size
                    and data["output_mtime_ns"] == output_stat.st_mtime_ns)
    except (OSError, ValueError, KeyError, TypeError):
        return True


def _frame_times(path: Path, at: float, runner: proc.KillableRun) -> list[float]:
    result = runner.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals",
                         f"{max(0, at):.6f}%{max(0, at) + 4:.6f}", "-show_frames", "-show_entries",
                         "frame=best_effort_timestamp_time", "-of", "json", str(path)],
                        check=True, timeout=30)
    return [float(f["best_effort_timestamp_time"]) for f in json.loads(result.stdout)["frames"]
            if "best_effort_timestamp_time" in f]


def verify_alignment(source: Path, preview: Path, samples: int = 20, *,
                     runner: proc.KillableRun | None = None) -> AlignmentResult:
    """Compare actual decoded PTS near evenly spaced positions, including both ends.

    Seeking lands on a preceding keyframe. Compare a source frame with its nearest
    preview PTS, rather than comparing different keyframe-relative frame ordinals.
    Cheap container frame counts are also checked when both are available.
    """
    if samples < 2:
        raise ValueError("At least two samples required")
    runner = runner or proc.KillableRun()
    original, copy = _probe(Path(source), runner), _probe(Path(preview), runner)
    sv, pv = _video(original), _video(copy)
    if abs(float(sv.get("start_time", 0)) - float(pv.get("start_time", 0))) > 0.000001:
        return AlignmentResult(False, 0, 0, "Video start_time differs")
    sc, pc = _frame_count(sv), _frame_count(pv)
    if sc is not None and pc is not None and sc != pc:
        return AlignmentResult(False, 0, 0, f"Frame count differs ({sc} / {pc})")
    rate = Fraction(sv.get("avg_frame_rate") or sv.get("r_frame_rate") or "24")
    tolerance = 0.5 / float(rate) if rate > 0 else 0.020
    start, duration = float(sv.get("start_time", 0)), _duration(original, sv)
    worst, checked = 0.0, 0
    for index in range(samples):
        runner.check_cancelled()
        at = start + max(0, duration - 0.1) * index / (samples - 1)
        times = _frame_times(Path(source), at, runner)
        if not times:
            return AlignmentResult(False, worst * 1000, checked, "No source frames at sample")
        target = min(times, key=lambda t: abs(t - at))
        candidates = _frame_times(Path(preview), target, runner)
        if not candidates:
            return AlignmentResult(False, worst * 1000, checked, "No preview frames at sample")
        error = min(abs(t - target) for t in candidates)
        worst = max(worst, error)
        checked += 1
        if error > tolerance:
            return AlignmentResult(False, worst * 1000, checked, "Frame PTS differs by more than half a frame")
    return AlignmentResult(True, worst * 1000, checked)


def generate_preview(source: Path, cache_dir: Path, episode_id: str,
                     options: PreviewVideoOptions = PreviewVideoOptions(), *,
                     progress: Callable[[float], None] | None = None,
                     runner: proc.KillableRun | None = None) -> PreviewVideoResult:
    """Generate into ``cache_dir/tablet`` and publish only after verification.

    Pass Project.cache_dir and Episode.id. A runner belongs to one sequential job
    and supports cancellation during probing, encoding and alignment checks.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]+", episode_id):
        raise ValueError("Invalid episode id")
    source = Path(source).resolve()
    folder = Path(cache_dir) / "tablet"
    destination, sidecar = folder / f"{episode_id}.mp4", folder / f"{episode_id}.json"
    if source == destination.resolve():
        raise ValueError("Preview must not overwrite source")
    runner = runner or proc.KillableRun()
    runner.check_cancelled()
    started, stat = time.monotonic(), source.stat()
    info = _probe(source, runner)
    video = _video(info)
    duration = _duration(info, video)
    encoder = "libx264"
    if options.mode != "cpu":
        available = nvenc_available(runner)
        if options.mode == "nvenc" and not available:
            raise RuntimeError("h264_nvenc is unavailable or its one-frame probe failed")
        if available:
            encoder = "h264_nvenc"
    width, height = (1920, 1080) if options.size == "1080p" else (1280, 720)
    bitrate = 5_000_000 if options.size == "1080p" else 2_500_000
    estimated = round(duration * (bitrate + 160_000) / 8)
    folder.mkdir(parents=True, exist_ok=True)
    fd, scratch = tempfile.mkstemp(prefix=f"{episode_id}-", suffix=".part", dir=folder)
    os.close(fd)
    part = Path(scratch)
    metadata = {"source_path": str(source), "source_size": stat.st_size,
                "source_mtime_ns": stat.st_mtime_ns, "options": asdict(options), "encoder": encoder,
                "duration": duration, "created_at": datetime.now(timezone.utc).isoformat()}
    start_time = float(video.get("start_time", 0))
    expected_frames = _frame_count(video) or duration * float(Fraction(video["avg_frame_rate"]))
    last_progress = 0.0

    def report(line: bytes):
        nonlocal last_progress
        runner.check_cancelled()
        if progress and line.startswith((b"out_time_us=", b"frame=")):
            value = line.strip().split(b"=", 1)[1]
            if value != b"N/A" and duration > 0 and expected_frames > 0:
                fraction = (int(value) / expected_frames if line.startswith(b"frame=")
                            else (int(value) / 1_000_000 - start_time) / duration)
                last_progress = max(last_progress, min(0.99, fraction))
                progress(last_progress)

    try:
        if progress:
            progress(0.0)
        command = ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y", "-copyts", "-i", str(source),
                   "-map", "0:v:0", "-map", f"0:a:{(options.audio_track or 1) - 1}" + ("?" if options.audio_track is None else ""), "-sn", "-dn",
                   "-map_metadata", "-1", "-map_chapters", "-1", "-vf",
                   f"scale=w='min(iw,{width})':h='min(ih,{height})':force_original_aspect_ratio=decrease:force_divisible_by=2",
                   "-c:v", encoder, "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", "4.1",
                   "-b:v", str(bitrate), "-maxrate", str(bitrate * 2), "-bufsize", str(bitrate * 2),
                   "-force_key_frames", "expr:if(isnan(prev_forced_t),1,gte(t,prev_forced_t+2))", "-fps_mode", "passthrough",
                   "-enc_time_base:v", "demux", "-video_track_timescale",
                   str(Fraction(video["time_base"]).denominator), "-avoid_negative_ts", "disabled",
                   "-c:a", "aac", "-profile:a", "aac_low", "-ac", "2", "-b:a", "160k",
                   "-movflags", "+faststart", "-progress", "pipe:1", "-nostats"]
        command += ["-preset", "p4" if encoder == "h264_nvenc" else "fast", "-f", "mp4", str(part)]
        runner.run(command, check=True, stdout_callback=report)
        verification = verify_alignment(source, part, runner=runner)
        metadata["verification"] = asdict(verification)
        metadata["frame_count"] = _frame_count(_video(_probe(part, runner)))
        if not verification.ok:
            # A failed attempt invalidates the cache, even if an older MP4 exists.
            write_json_atomic(sidecar, metadata)
            raise AlignmentError(verification)
        current = source.stat()
        if (current.st_size, current.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
            raise RuntimeError("Source changed during generation")
        runner.check_cancelled()
        output_stat = part.stat()
        actual = output_stat.st_size
        metadata.update(output_size=actual, output_mtime_ns=output_stat.st_mtime_ns)
        # Invalidate the old pair before publishing, so an interrupted sidecar write
        # cannot make an old successful record describe a newly replaced video.
        sidecar.unlink(missing_ok=True)
        os.replace(part, destination)
        write_json_atomic(sidecar, metadata)
        elapsed = time.monotonic() - started
        if progress:
            progress(1.0)
        return PreviewVideoResult(destination, sidecar, encoder, estimated, actual, elapsed,
                                  duration, metadata["frame_count"], verification)
    finally:
        part.unlink(missing_ok=True)
