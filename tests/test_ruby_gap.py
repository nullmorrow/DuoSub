"""The furigana gap is measured between the outlines of the kanji and the reading (巌窟王 EP02: a 3.1 px kanji
outline and a 2.1 px kana outline swallowed the 2 px gap, so the readings sat on the kanji)."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from subkit.ass.document import AssDocument, Event, Style
from subkit.ass.text import VisibleText, line_tag
from subkit.core import karaoke as kara
from subkit.core.export import ExportOptions, build_ass
from subkit.karaoke_fx import ktv
from subkit.proc import run
from subkit.ruby.generate import RubyGenerator, RubyJob, RubyPiece
from subkit.ruby.measure import Box
from tests.test_karaoke_fx import ktv_fixture
from tests.test_ruby_centering import actual_template, document


def placed_y(text, spans, *, base_outline=0.0, ruby_outline=0.0, extra=()):
    doc = AssDocument()
    doc.script_info = [("PlayResX", "1920"), ("PlayResY", "1080")]
    doc.styles = [Style.new("Default", Fontsize=48, Fontname="MS Gothic", Outline=base_outline, Shadow=0),
                  Style.new("Default.Ruby", Fontsize=24, Fontname="MS Gothic", Outline=ruby_outline, Shadow=0),
                  *extra]
    measurer = SimpleNamespace(playres_x=1920, playres_y=1080, anchor_x=lambda *args: 960)
    gen = RubyGenerator(doc, measurer, gap=2.0)
    gen._metrics = {"Default": (60, 5, 50), "Default.Ruby": (30, 2, 25)}
    pieces = [RubyPiece(a, b, "かな") for a, b in spans]
    job = RubyJob(Event(style="Default", text=text), "Default.Ruby", pieces, prefer_center=True)
    boxes = [Box(600 + i * 60, 650 + i * 60, 5, 50) for i in range(len(VisibleText(text).text))]
    gen._layout_job(job, boxes, [Box(940, 980, 2, 26) for _ in pieces])
    return [geom["y"] for geom in job.geoms]


class OutlinesInTheGap(unittest.TestCase):
    def test_both_style_outlines_are_added_to_the_gap(self):
        [bare] = placed_y("状況に", [(0, 2)])
        [edged] = placed_y("状況に", [(0, 2)], base_outline=3.1, ruby_outline=2.1)
        self.assertAlmostEqual(bare - edged, 5.2)

    def test_the_lines_own_bord_replaces_the_style_outline(self):
        [bare] = placed_y("状況に", [(0, 2)])
        [thick] = placed_y(r"{\bord6}状況に", [(0, 2)], base_outline=3, ruby_outline=2)
        [none] = placed_y(r"{\bord0}状況に", [(0, 2)], base_outline=3, ruby_outline=2)
        [ybord] = placed_y(r"{\bord1\ybord5}状況に", [(0, 2)], base_outline=3, ruby_outline=2)
        self.assertAlmostEqual(bare - thick, 8)
        self.assertAlmostEqual(bare - none, 2)
        self.assertAlmostEqual(bare - ybord, 7)

    def test_a_reset_to_another_style_uses_that_styles_outline(self):
        thick = Style.new("Thick", Fontsize=48, Fontname="MS Gothic", Outline=5, Shadow=0)
        [bare] = placed_y("状況に", [(0, 2)])
        [switched] = placed_y(r"{\bord9\rThick}状況に", [(0, 2)], base_outline=1, ruby_outline=2, extra=[thick])
        [back] = placed_y(r"{\bord9\r}状況に", [(0, 2)], base_outline=1, ruby_outline=2)
        self.assertAlmostEqual(bare - switched, 7)
        self.assertAlmostEqual(bare - back, 3)

    def test_one_line_keeps_one_height_when_the_outline_changes_inside_it(self):
        first, second = placed_y(r"状況に{\bord8}言葉", [(0, 2), (3, 5)], base_outline=3, ruby_outline=2)
        [bare] = placed_y("状況に", [(0, 2)])
        self.assertEqual(first, second)
        self.assertAlmostEqual(bare - first, 10)


class KtvTopSlot(unittest.TestCase):
    def test_the_top_band_makes_room_for_the_outlines_and_the_bottom_band_stays(self):
        doc, tpl = ktv_fixture(ruby=True)
        views = {m.id: kara.effective(doc, m) for m in doc.members.values() if m.lane == "original"}
        slots = ktv.song_slots(doc, views)
        generator = SimpleNamespace(block_top=lambda event, lines: 1000.0,
                                    line_height=lambda name: 25.0 if name.endswith(".Ruby") else 50.0)

        def placed(base_outline, ruby_outline):
            out = AssDocument()
            out.script_info = [("PlayResX", "1920"), ("PlayResY", "1080")]
            out.styles = [st.copy(st.name) for st in tpl.styles] + [tpl.styles[0].copy("OP.JP.Ruby")]
            for st in out.styles:
                st.set("Outline", ruby_outline if st.name.endswith(".Ruby") else base_outline)
            styles = {mid: doc.members[mid].style for mid in slots}
            return {mid: slot for mid, slot in ktv.position_slots(doc, slots, out, styles, generator, 2.0).items()}

        bare, edged = placed(0, 0), placed(3, 2)
        self.assertEqual({slot.index for slot in bare.values()}, {0, 1})
        for mid, slot in bare.items():
            with self.subTest(member=mid, slot=slot.index):
                # the top band sits lower by the outlines its furigana now clear; the bottom band keeps its margins
                self.assertAlmostEqual(edged[mid].y - slot.y, 5 if slot.index == 0 else 0)


class RenderedOutlineGap(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="duosub_ruby_gap_")
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)

    def export(self, base_outline, ruby_outline):
        template = actual_template()
        for style in template.styles:
            if style.name in ("JP", "JP.Ruby"):
                style.set("Outline", base_outline if style.name == "JP" else ruby_outline)
                style.set("OutlineColour", "&H00FFFFFF")
        ass, report = build_ass(document((("国だ", 0, 1, "くに"),)), {}, template, self.path,
                                ExportOptions(mode="preview"), measure_cache=self.path / "render.sqlite3")
        rows = list(zip(ass.events, report.owners))
        return ass, next(e.copy() for e, o in rows if o["kind"] == "base"), next(e.copy() for e, o in rows if o["kind"] == "ruby")

    def test_a_real_1080p_frame_leaves_the_gap_between_the_outlines(self):
        _ass, _base, bare = self.export(0, 0)
        ass, base, ruby = self.export(4, 3)
        y = lambda event: line_tag(event.text, "pos").float_args()[1]
        self.assertAlmostEqual(y(bare) - y(ruby), 7)
        path = self.path
        base.text = r"{\alpha&H00&}国{\alpha&HFF&}だ"
        base.start, base.end, ruby.start, ruby.end = 0, 100, 100, 200
        ass.events = [base, ruby]
        ass.save(path / "gap.ass")
        rendered = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=black:s=1920x1080:r=1:d=2", "-vf", "ass=gap.ass,format=rgb24", "-frames:v", "2",
                        "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], cwd=path, capture_output=True, timeout=60)
        self.assertEqual(rendered.returncode, 0, rendered.stderr.decode("utf-8", "replace"))
        kanji, reading = np.frombuffer(rendered.stdout, np.uint8).reshape(2, 1080, 1920, 3).max(axis=3)
        kanji_top = int(np.where((kanji >= 128).any(axis=1))[0].min())
        reading_bottom = int(np.where((reading >= 128).any(axis=1))[0].max()) + 1
        # The outlines stay apart (they overlapped by about 5 px before).  libass's soft outline edge is fainter than
        # the threshold for about a pixel on each side, and く／に end a little above the あ the layout measures.
        self.assertGreaterEqual(kanji_top - reading_bottom, 1)
        self.assertLessEqual(kanji_top - reading_bottom, 6)


if __name__ == "__main__":
    unittest.main()
