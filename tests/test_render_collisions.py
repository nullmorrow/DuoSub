"""Collision placement against deterministic boxes and continuous libass renders."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from subkit.ass import AssDocument, Event, Style
from subkit.core.layout_index import LayoutIndex, Rect
from subkit.core.render_collisions import CollisionEvent, build_collision_events, place
from subkit.proc import run


class PlacementTests(unittest.TestCase):
    def test_expired_touching_and_other_layer_boxes_do_not_push(self):
        events = [
            CollisionEvent(0, 0, 1, 2, 0, True, -1, Rect(0, 0, 10, 10)),
            CollisionEvent(1, 0, 2, 9, 1, True, -1, Rect(0, 0, 10, 10)),
            CollisionEvent(2, 0, 3, 9, 2, True, -1, Rect(10, 0, 20, 10)),
            CollisionEvent(3, 0, 4, 9, 3, True, -1, Rect(0, 10, 10, 20)),
            CollisionEvent(4, 1, 4, 9, 4, True, -1, Rect(0, 0, 10, 10)),
            CollisionEvent(5, 0, 4, 9, 5, False, -1, Rect(0, 0, 10, 10)),
            CollisionEvent(6, 0, 4, 5, 6, True, -1, Rect(5, 4, 5, 8)),
        ]
        result = place(events)
        self.assertEqual([(p.shift_px, p.pushed_by) for p in result.values()], [(0, None)] * 7)

    def test_chain_reports_the_box_that_sets_the_final_shift(self):
        box = Rect(0, 40, 10, 50)
        for direction in (-1, 1):
            with self.subTest(direction=direction):
                events = [CollisionEvent(i, 0, start, 10, i, True, direction, box)
                          for i, start in enumerate((1, 1, 2))]
                result = place(reversed(events))
                self.assertEqual([(result[i].shift_px, result[i].pushed_by) for i in range(3)],
                                 [(0, None), (10 * direction, 0), (20 * direction, 1)])
                self.assertEqual(result[2].box, box.moved(0, 20 * direction))

    def test_start_time_takes_precedence_and_position_persists(self):
        box = Rect(0, 20, 10, 30)
        events = [
            CollisionEvent(0, 0, 2, 8, 0, True, -1, box),
            CollisionEvent(1, 0, 1, 4, 1, True, -1, box),
            CollisionEvent(2, 0, 4, 8, 2, True, -1, box),
            CollisionEvent(3, 0, 5, 8, 3, True, -1, box),
        ]
        result = place(events)
        self.assertEqual([(result[i].shift_px, result[i].pushed_by) for i in range(4)],
                         [(-10, 1), (0, None), (0, None), (-20, 0)])


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
class LibassCollisionTests(unittest.TestCase):
    def setUp(self):
        self.ass = AssDocument()
        self.ass.set_info("PlayResX", 320)
        self.ass.set_info("PlayResY", 240)
        self.ass.styles = [Style.new("Default", Fontname="Arial", Fontsize=28, Outline=0, MarginV=20)]
        scratch = tempfile.TemporaryDirectory(prefix="collision-test-")
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.addCleanup(lambda: (self.folder / "collision.ass").unlink(missing_ok=True))

    def add(self, start, *, end=14, layer=0, text="Hello", tags="", style="Default", **kwargs):
        # In ASS the three colors are written in BGR order.
        colors = ("0000FF", "00FF00", "FF0000")
        color = colors[len(self.ass.events)]
        event = Event(layer=layer, start=start, end=end, style=style,
                      text=rf"{{\1c&H{color}&{tags}}}" + text, **kwargs)
        self.ass.events.append(event)

    def rendered_shifts(self, samples):
        """Render the overlap continuously, then each event alone in the same clip."""
        original = self.ass.events
        document = self.ass.copy()
        reference_start = max(event.end for event in original) + 1
        for i, event in enumerate(original):
            start = reference_start + 2 * i
            document.events.append(event.copy(start=start, end=start + 1))
        frame_count = reference_start + 2 * len(original)
        document.save(self.folder / "collision.ass")
        result = run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                      "color=c=black:s=320x240:r=100,format=rgb24",
                      "-vf", "ass=collision.ass", "-frames:v", str(frame_count),
                      "-c:v", "rawvideo", "-threads:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                     cwd=self.folder, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        frames = np.frombuffer(result.stdout, dtype=np.uint8).reshape(frame_count, 240, 320, 3)

        def ink_top(frame, channel):
            ink = (frame[:, :, channel] > 64) & (np.max(np.delete(frame, channel, axis=2), axis=2) < 32)
            rows = np.flatnonzero(ink.any(axis=1))
            self.assertGreater(len(rows), 0, f"no ink for event {channel}")
            return int(rows[0])

        return {
            (i, when): ink_top(frames[when], i) - ink_top(frames[reference_start + 2 * i], i)
            for i, when in samples
        }

    def verify(self, samples, pushers):
        layout = LayoutIndex(self.ass, [])
        self.addCleanup(layout.close)
        events = build_collision_events(self.ass, layout)
        placements = place(events)
        self.assertEqual({i: p.pushed_by for i, p in placements.items()}, pushers)
        actual = self.rendered_shifts(samples)
        for (i, when), observed in actual.items():
            estimate = placements[i].shift_px if i in placements else 0
            with self.subTest(event=i, frame=when):
                self.assertLessEqual(abs(estimate - observed), 2, f"estimated {estimate}, actual {observed}")
        return actual

    def test_bottom_alignment_pushes_up(self):
        self.add(2)
        self.add(4)
        actual = self.verify([(0, 5), (1, 5)], {0: None, 1: 0})
        self.assertLess(actual[1, 5], -20)

    def test_top_alignment_pushes_down(self):
        self.add(2, tags=r"\an8")
        self.add(4, tags=r"\an8")
        actual = self.verify([(0, 5), (1, 5)], {0: None, 1: 0})
        self.assertGreater(actual[1, 5], 20)

    def test_middle_alignment_pushes_down(self):
        self.add(2, tags=r"\an5")
        self.add(4, tags=r"\a10")
        actual = self.verify([(0, 5), (1, 5)], {0: None, 1: 0})
        self.assertGreater(actual[1, 5], 20)

    def test_different_layers_do_not_push(self):
        self.add(2, tags=r"\an1")
        self.add(4, tags=r"\an1", text="Hello world", layer=1)
        self.verify([(0, 2), (1, 5)], {0: None, 1: None})

    def test_position_origin_move_and_transform_neither_push_nor_get_pushed(self):
        for tag in (r"\pos(160,220)", r"\org(160,220)", r"\move(160,220,160,220)",
                    r"\t(\frz0)"):
            with self.subTest(tag=tag):
                self.ass.events.clear()
                self.add(2, text="A very wide line")
                self.add(4, tags=tag)
                self.verify([(0, 2), (1, 5)], {0: None})
                self.ass.events.clear()
                self.add(2, tags=tag, text="A very wide line")
                self.add(4)
                self.verify([(0, 2), (1, 5)], {1: None})

    def test_scrolling_effects_do_not_push(self):
        for effect in ("Banner;10", "Scroll up;0;240;10", "Scroll down;0;240;10"):
            with self.subTest(effect=effect):
                self.ass.events.clear()
                self.add(2, text="A very wide line", effect=effect)
                self.add(4)
                self.verify([(1, 5)], {1: None})

    def test_simultaneous_starts_use_export_order(self):
        self.add(3)
        self.add(3)
        actual = self.verify([(0, 3), (1, 3)], {0: None, 1: 0})
        self.assertLess(actual[1, 3], -20)

    def test_line_does_not_fall_back_after_pusher_ends(self):
        self.add(2, end=6)
        self.add(4)
        actual = self.verify([(1, 5), (1, 6), (1, 13)], {0: None, 1: 0})
        self.assertEqual(actual[1, 5], actual[1, 6])
        self.assertEqual(actual[1, 6], actual[1, 13])

    def test_three_lines_push_in_a_chain(self):
        self.add(2)
        self.add(4)
        self.add(6)
        self.verify([(0, 7), (1, 7), (2, 7)], {0: None, 1: 0, 2: 1})

    def test_song_and_dialogue_use_their_own_sizes_margins_and_borders(self):
        self.ass.styles.extend([
            Style.new("ED.JP", Fontsize=42, Outline=3.2, MarginV=18),
            Style.new("Dialogue.JP", Fontsize=34, Outline=1, MarginV=22),
        ])
        self.add(2, text="Song", style="ED.JP")
        self.add(4, text="Dialogue", style="Dialogue.JP", margin_v=2, tags=r"\ybord2.7")
        actual = self.verify([(0, 5), (1, 5)], {0: None, 1: 0})
        self.assertLess(actual[1, 5], -30)

    def test_hard_and_automatic_wrap_use_per_line_font_metrics(self):
        self.add(2, tags=r"\an8\q0", text=r"One Two Three Four Five Six\N{\fs42}Tall",
                 margin_l=85, margin_r=85)
        self.add(4, tags=r"\an8", text="Text")
        actual = self.verify([(0, 5), (1, 5)], {0: None, 1: 0})
        self.assertGreater(actual[1, 5], 84)

    def test_unpositioned_drawing_pushes_text(self):
        self.add(2, tags=r"\p1", text="m 0 0 l 80 0 80 30 0 30")
        self.add(4)
        actual = self.verify([(0, 5), (1, 5)], {0: None, 1: 0})
        self.assertLess(actual[1, 5], -20)

    def test_layout_boxes_touch_without_pushing_at_whole_pixel_edges(self):
        rectangle = "m 0 0 l 80 0 80 30 0 30"
        for margins in ({"margin_l": 90}, {"margin_v": 50}):
            with self.subTest(margins=margins):
                self.ass.events.clear()
                self.add(2, tags=r"\an7\p1", text=rectangle)
                self.add(4, tags=r"\an7\p1", text=rectangle, **margins)
                actual = self.verify([(0, 5), (1, 5)], {0: None, 1: None})
                self.assertEqual(list(actual.values()), [0, 0])

    def test_cached_collision_box_tracks_named_style_resets(self):
        style = Style.new("Other", Fontsize=20)
        self.ass.styles.append(style)
        self.add(2, text=r"A {\rOther}Tall")
        heights = []
        cache = self.folder / "render.sqlite3"
        for size in (20, 60):
            style.set("Fontsize", size)
            layout = LayoutIndex(self.ass, [], measure_cache=cache)
            try:
                [event] = build_collision_events(self.ass, layout)
                heights.append(event.box.y1 - event.box.y0)
            finally:
                layout.close()
        self.assertGreater(heights[1] - heights[0], 25)

    def test_builder_ignores_comments_empty_text_and_nonpositive_durations(self):
        self.ass.events = [
            Event(kind="Comment", start=2, end=8, text="Text"),
            Event(start=4, end=4, text="Text"),
            Event(start=5, end=4, text="Text"),
            Event(start=4, end=8, text=r"{\fs30}  \N {notes}"),
        ]
        layout = LayoutIndex(self.ass, [])
        self.addCleanup(layout.close)
        self.assertEqual(build_collision_events(self.ass, layout), [])
