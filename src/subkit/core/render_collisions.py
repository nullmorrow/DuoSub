"""Static collision placement for ASS events in continuous playback.

libass 0.17.4 moves bottom-aligned events up and top/middle events down.
Explicit positions, origins, scrolling and \\t transforms disable collisions.
Events starting on the same video frame use ReadOrder; without a frame grid,
we use start time followed by ReadOrder. Positions are in PlayRes pixels.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..ass.resample import is_scroll_effect
from ..ass.text import tokenize

if TYPE_CHECKING:
    from ..ass import AssDocument
    from .layout_index import LayoutIndex, Rect


@dataclass(frozen=True)
class CollisionEvent:
    index: int
    layer: int
    start_cs: int
    end_cs: int
    read_order: int
    detect_collisions: bool
    shift_direction: int
    box: Rect


@dataclass(frozen=True)
class Placement:
    shift_px: float
    pushed_by: int | None
    box: Rect


def place(events: Iterable[CollisionEvent]) -> dict[int, Placement]:
    """Place new events against the still-active boxes on their own layer."""
    active = defaultdict(list)
    placements = {}
    for event in sorted(events, key=lambda item: (item.start_cs, item.read_order)):
        box = event.box
        if (not event.detect_collisions or event.start_cs >= event.end_cs
                or box.x0 >= box.x1 or box.y0 >= box.y1):
            placements[event.index] = Placement(0, None, box)
            continue

        fixed = [item for item in active[event.layer] if item.end_cs > event.start_cs]
        shift = 0
        pushed_by = None
        down = event.shift_direction > 0
        # libass walks increasing top coordinates going down, and reverse
        # order going up. Keep the original box as the reference for each shift.
        ordered = sorted(fixed, key=lambda item: (placements[item.index].box.y0, item.read_order))
        for prior in ordered if down else reversed(ordered):
            other = placements[prior.index].box
            if (box.x1 > other.x0 and box.x0 < other.x1
                    and box.y1 + shift > other.y0 and box.y0 + shift < other.y1):
                shift = other.y1 - box.y0 if down else other.y0 - box.y1
                pushed_by = prior.index
        placements[event.index] = Placement(shift, pushed_by, box.moved(0, shift))
        fixed.append(event)
        active[event.layer] = fixed
    return placements


def build_collision_events(ass: AssDocument, layout: LayoutIndex) -> list[CollisionEvent]:
    """Measure eligible events in export order, independently of their owners."""
    indices = []
    for i, event in enumerate(ass.events):
        if not event.is_dialogue or event.duration <= 0 or is_scroll_effect(event.effect):
            continue
        tokens = tokenize(event.text)
        if any(tag.name in {"pos", "move", "org", "t"} and tag.paren
               for token in tokens for tag in token.tags):
            continue
        if any(token.kind in ("text", "drawing") and token.raw.strip() for token in tokens):
            indices.append(i)

    return [
        CollisionEvent(i, ass.events[i].layer, ass.events[i].start, ass.events[i].end,
                       i, True, -1 if alignment <= 3 else 1, box)
        for i, (alignment, box) in layout.collision_boxes(indices).items()
    ]
