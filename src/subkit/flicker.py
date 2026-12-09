"""Close short blank intervals between subtitles by making adjacent edges touch.
Measure on the exported centisecond grid: a positive gap shorter than the
configured frame count flickers, while a touch or a longer gap can stay as is.
"""

from fractions import Fraction


FLICKER_GAP_FRAMES = 2
FALLBACK_FPS = Fraction(24000, 1001)


def fps_from_metadata(metadata) -> Fraction | None:
    for key in ("avg_frame_rate", "r_frame_rate", "fps"):
        try:
            value = Fraction(str(metadata.get(key, "")))
        except (ValueError, ZeroDivisionError):
            continue
        if value > 0:
            return value
    return None


def flicker_limit_ms(fps: float | int | str | Fraction | None = None,
                     frames: int = FLICKER_GAP_FRAMES) -> float:
    rate = fps_from_metadata({"fps": fps}) or FALLBACK_FPS
    return float(frames * 1000 / rate)


def shown_gap_ms(end_ms: float, start_ms: float) -> int:
    # Match core.export.ms_to_cs without importing the export pipeline.
    return (((int(round(start_ms)) + 5) // 10) - ((int(round(end_ms)) + 5) // 10)) * 10


def is_flicker_gap(end_ms: float, start_ms: float, limit_ms: float | None) -> bool:
    return limit_ms is not None and 0 < shown_gap_ms(end_ms, start_ms) < limit_ms
