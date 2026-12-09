"""Karaoke effect presets keep the alpha of the style's sung and unsung colours."""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from subkit.ass.document import Event, Style
from subkit.core import karaoke as kara
from subkit.core.export import ExportOptions, build_ass
from subkit.karaoke_fx import EFFECTS, FxContext, FxGlyph, get_effect
from subkit.karaoke_fx.base import alpha, fill_alphas, fills, paint
from subkit.proc import run
from tests.test_karaoke_fx import fixture, ktv_fixture

UNSUNG, SUNG = "&H90FF0000", "&H00FFFFFF"      # blue at alpha 90, opaque white
DISTINCT = {"color": "#00FF00", "glow_color": "#00FF00"}


def style(secondary=UNSUNG, primary=SUNG, outline="&H00000000"):
    return Style.new("Default", PrimaryColour=primary, SecondaryColour=secondary, OutlineColour=outline)


def generate(name, st, **params):
    fx = get_effect(name)
    values = {k: v for k, v in DISTINCT.items() if k in fx.schema}
    values.update(params)
    g = FxGlyph(Event(style="Default"), (200, 180, 240, 230), "", "H", 200, 180,
                [(0, 2000, 2300), (1, 2300, 2600)])
    return fx.generate(FxContext("m", 1000, 3000, st, [g], fx.resolve(values)))


class AlphaHelpers(unittest.TestCase):
    def test_alpha_byte_of_style_colours(self):
        self.assertEqual(alpha("&H90FFFFFF"), "&H90&")
        self.assertEqual(alpha("&h90ffffff&"), "&H90&")
        self.assertEqual(alpha("&H00202020"), "&H00&")
        self.assertEqual(alpha("&HFFFFFF"), "&H00&")
        self.assertEqual(alpha("#FFFFFF"), "&H00&")

    def test_alpha_is_written_only_when_states_differ(self):
        self.assertEqual(fill_alphas(style("&H000000FF", "&H00FFFFFF")), ("", ""))
        self.assertEqual(fill_alphas(style("&H400000FF", "&H40FFFFFF")), ("", ""))
        self.assertEqual(fills(style("&H000000FF", "&H00FFFFFF")), ("\\1c&H0000FF&", "\\1c&HFFFFFF&"))
        self.assertEqual(fills(style()), ("\\1c&HFF0000&\\1a&H90&", "\\1c&HFFFFFF&\\1a&H00&"))

    def test_paint_changes_colour_and_alpha_in_one_transform(self):
        g = FxGlyph(Event(), (0, 0, 10, 10), "", "H", 0, 0, [(0, 2000, 2300)])
        ctx = FxContext("m", 1000, 3000, style(), [g], {})
        self.assertEqual(paint(ctx, g, 1500),
                         "\\1c&HFF0000&\\1a&H90&\\t(499,500,\\1c&HFFFFFF&\\1a&H00&)")
        # A segment that starts after the beat begins sung: no t(0,1) replay.
        self.assertEqual(paint(ctx, g, 2000), "\\1c&HFFFFFF&\\1a&H00&")
        self.assertEqual(paint(ctx, g, 2500), "\\1c&HFFFFFF&\\1a&H00&")
        same = FxContext("m", 1000, 3000, style("&H000000FF", "&H00FFFFFF"), [g], {})
        self.assertEqual(paint(same, g, 1500), "\\1c&H0000FF&\\t(499,500,\\1c&HFFFFFF&)")
        self.assertEqual(paint(same, g, 2500), "\\1c&HFFFFFF&")


class EffectsCarryAlpha(unittest.TestCase):
    def test_equal_alphas_add_no_alpha_tag(self):
        for fx in EFFECTS:
            for colours in (("&H000000FF", "&H00FFFFFF"), ("&H600000FF", "&H60FFFFFF")):
                with self.subTest(effect=fx.name, colours=colours):
                    for e in generate(fx.name, style(*colours)):
                        self.assertNotIn("\\1a", e.text)

    def test_every_fill_state_carries_its_alpha(self):
        for fx in EFFECTS:
            with self.subTest(effect=fx.name):
                text = "".join(e.text for e in generate(fx.name, style()))
                self.assertIn("\\1c&HFF0000&\\1a&H90&", text)
                for colour in re.findall(r"\\1c&HFF0000&(?:\\1a&H[0-9A-F]{2}&)?", text):
                    self.assertEqual(colour, "\\1c&HFF0000&\\1a&H90&")
                for colour in re.findall(r"\\1c&HFFFFFF&(?:\\1a&H[0-9A-F]{2}&)?", text):
                    self.assertEqual(colour, "\\1c&HFFFFFF&\\1a&H00&")

    def test_beat_transform_switches_colour_and_alpha_together(self):
        for name in ("glow", "pop", "fade", "bounce", "morph"):
            with self.subTest(effect=name):
                first = generate(name, style())[0].text if name != "glow" else next(
                    e.text for e in generate(name, style()) if "\\bord" not in e.text)
                self.assertRegex(first, r"\\1c&HFF0000&\\1a&H90&\\t\(\d+,\d+,\\1c&HFFFFFF&\\1a&H00&\)")

    def test_colour_preset_targets_keep_sung_alpha(self):
        for params in ({}, {"colors": ["#00FF00", "#0000FF"]}, {"rainbow": True}):
            with self.subTest(params=params):
                text = "".join(e.text for e in generate("color", style(), **params))
                self.assertIn("\\1c&HFF0000&\\1a&H90&", text)
                targets = re.findall(r"\\t\(\d+,\d+,(\\1c&H[0-9A-F]{6}&[^)]*)\)", text)
                self.assertEqual(len(targets), 2)
                for target in targets:
                    self.assertTrue(target.endswith("\\1a&H00&"), target)

    def test_wipe_layers(self):
        events = generate("wipe", style())
        base = [e.text for e in events if "\\clip" not in e.text]
        overlay = [e.text for e in events if "\\clip" in e.text]
        self.assertTrue(base and overlay)
        for text in base:
            self.assertIn("\\1c&HFF0000&\\1a&H90&", text)
        for text in overlay:
            self.assertIn("\\1c&HFFFFFF&\\1a&H00&\\clip(", text)

    def test_outline_alpha_is_left_to_the_style(self):
        for outline in ("&H50202020", "&H00202020"):
            with self.subTest(outline=outline):
                text = "".join(e.text for e in generate("glow", style(outline=outline)))
                self.assertIn("\\3c&H202020&", text)          # restored after the beat
                self.assertNotIn("\\3a", text)
                self.assertNotIn("\\alpha", text)

    def test_glow_layer_colour_is_unchanged(self):
        layer = [e.text for e in generate("glow", style()) if "\\bord" in e.text]
        self.assertTrue(layer)
        for text in layer:
            self.assertIn("\\1c&H00FF00&\\3c&H00FF00&\\bord4\\blur4", text)
            self.assertNotIn("\\1a", text)


class KtvWithoutEffect(unittest.TestCase):
    def export(self, doc, tpl):
        with tempfile.TemporaryDirectory(prefix="fxa-", dir=os.environ.get("TEMP")) as folder:
            return build_ass(doc, {}, tpl, Path(folder), ExportOptions(playres=(960, 540)),
                             measure_cache=Path(folder) / "m.sqlite3")

    def test_ktv_slot_without_effect_carries_alpha(self):
        doc, tpl = ktv_fixture("none", starts=(1000, 2000, 2100))
        for st in tpl.styles:
            st.set("SecondaryColour", UNSUNG)
        ass, rep = self.export(doc, tpl)
        jp = [e.text for e, o in zip(ass.events, rep.owners) if o["member"].startswith("JP_")]
        self.assertEqual(len(jp), 3)
        for text in jp:
            self.assertRegex(text, r"^\{\\1c&HFF0000&\\1a&H90&\\t\(\d+,\d+,\\1c&HFFFFFF&\\1a&H00&\)\}")

    def test_ktv_slot_with_equal_alphas_is_unchanged(self):
        doc, tpl = ktv_fixture("none", starts=(1000, 2000, 2100))
        ass, rep = self.export(doc, tpl)
        jp = [e.text for e, o in zip(ass.events, rep.owners) if o["member"].startswith("JP_")]
        for text in jp:
            self.assertRegex(text, r"^\{\\1c&H0000FF&\\t\(\d+,\d+,\\1c&HFFFFFF&\)\}")
            self.assertNotIn("\\1a", text)


@unittest.skipUnless(shutil.which("ffmpeg"), "requires host ffmpeg/libass")
class LibassUnsungAlpha(unittest.TestCase):
    """Rendered glow keeps the unsung text as transparent as plain \\kf."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fxa-", dir=os.environ.get("TEMP"))
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def export(self, name):
        doc, tpl = fixture(name)
        m = doc.members["m_fx"]
        m.start, m.end = 500, 3000
        beats = kara.derive(doc, m)
        for i, b in enumerate(beats):
            b.t0, b.t1, b.by = 1500 + i*500, 2000 + i*500, "manual"
        doc.karaoke["k_fx"] = kara.beats_to_track(m, beats, effect={"preset": name, "params": {}})
        st = tpl.styles[0]
        st.set("PrimaryColour", "&H00FFFFFF")
        st.set("SecondaryColour", "&H90FFFFFF")
        st.set("OutlineColour", "&H00000000")
        ass, _ = build_ass(doc, {}, tpl, self.path, ExportOptions(playres=(960, 540)),
                           measure_cache=self.path / "measure.sqlite3")
        return ass

    def render(self, ass, ms):
        (self.path / "frame.ass").write_text(ass.serialize(), encoding="utf-8-sig")
        proc = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=black:s=960x540:r=100:d=0.01", "-vf",
                    f"setpts=PTS+{ms/1000}/TB,ass=frame.ass,format=rgb24", "-frames:v", "1",
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], cwd=self.path,
                   capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        return np.frombuffer(proc.stdout, dtype=np.uint8).reshape(540, 960, 3).max(axis=2)

    def test_unsung_glow_matches_kf_and_sung_never_flashes_back(self):
        kf, glow, pop = self.export("kf"), self.export("glow"), self.export("pop")
        full = self.render(kf, 2900)                      # everything sung: the text mask
        mask = full >= 200
        self.assertGreater(mask.sum(), 100)
        unsung_kf = np.median(self.render(kf, 1000)[mask])
        unsung_glow = np.median(self.render(glow, 1000)[mask])
        self.assertLess(unsung_kf, 160)                   # 0x90 alpha on black
        self.assertLessEqual(abs(int(unsung_glow) - int(unsung_kf)), 12)
        # The first glyph is sung from 1500 ms. Pop rescales it, so look at the
        # ink of the left half instead of the static mask: unsung ink stays
        # near 0x6F, sung ink reaches white.
        split = int(np.nonzero(mask.any(axis=0))[0].mean())
        for name, ass in (("glow", glow), ("pop", pop)):
            for ms in range(1500, 1710, 10):
                with self.subTest(effect=name, ms=ms):
                    half = self.render(ass, ms)[:, :split]
                    self.assertGreater(np.percentile(half[half > 40], 90), 200)


if __name__ == "__main__":
    unittest.main()
