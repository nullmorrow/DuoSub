"""Scrolling effects (Banner / Scroll) on a larger canvas (巌窟王, 2026-12-03).

A fansub's 640x360 translator notes scroll with Banner;12;0;90: 12 ms per canvas pixel.  Exported on the
1920x1080 template the field was copied as it was, so the notes crossed the screen at a third of the speed and the
long ones never finished.  The source line's own field is now rescaled with the canvas; a field set in DuoSub (or
rewritten in the project file) is the episode's already and stays as written.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from subkit import templates as T
from subkit.ass.document import AssDocument
from subkit.ass.resample import is_scroll_effect, scale_effect
from subkit.core.export import ExportOptions, build_ass
from subkit.core.importer import import_source
from subkit.core.merge import runs_of_event
from subkit.core.ops import Editor
from subkit.core.render_origin import EFFECT_OWN, effect_from_source, source_effect
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import document_from_json, document_to_json
from tests import test_convert_ui as fixtures

SOURCE = "\n".join((
    "[Script Info]", "ScriptType: v4.00+", "PlayResX: {x}", "PlayResY: {y}", "",
    "[V4+ Styles]",
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
    "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
    "MarginR, MarginV, Encoding",
    "Style: Note,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,8,10,10,10,1", "",
    "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    "Dialogue: 0,0:00:01.00,0:00:16.80,Note,,0,0,0,Banner;12;0;90,注：一条很长的译注，从右往左滚过画面",
    "Dialogue: 0,0:00:17.00,0:00:25.00,Note,,0,0,0,Banner;10;0;90,注：洛可可",
    "Dialogue: 0,0:00:26.00,0:00:34.00,Note,,0,0,0,Scroll up;0;50;70;20,往上滚的旁白",
    "Dialogue: 0,0:00:35.00,0:00:37.00,Note,,0,0,0,,不滚动的一行", ""))
CONVERTED = ["Banner;4;0;270", "Banner;3;0;270", "Scroll up;0;150;23;60", ""]


class ScaleEffect(unittest.TestCase):
    def test_banner_and_scroll(self):
        self.assertEqual(scale_effect("Banner;12;0;90", 3, 3), "Banner;4;0;270")
        self.assertEqual(scale_effect("Banner;10;0;90", 3, 3), "Banner;3;0;270")      # 3.33: renderers read 3
        self.assertEqual(scale_effect("Scroll up;0;50;70;20", 3, 3), "Scroll up;0;150;23;60")
        self.assertEqual(scale_effect("Scroll down;10;300;30;0", 3, 3), "Scroll down;30;900;10;0")
        # Banner follows the width, Scroll the height
        self.assertEqual(scale_effect("Banner;12;0;90", 3, 2), "Banner;4;0;270")
        self.assertEqual(scale_effect("Scroll up;0;50;70;20", 3, 2), "Scroll up;0;100;35;40")
        self.assertEqual(scale_effect("Banner;4;0;270", 1 / 3, 1 / 3), "Banner;12;0;90")   # and back down

    def test_same_canvas_or_scrolling_axis_is_untouched(self):
        for effect in ("Banner;12;0;90", "Banner; 12 ;0;90", "Scroll up;0;50;70;20", "Banner;12.5"):
            with self.subTest(effect=effect):
                self.assertEqual(scale_effect(effect, 1, 1), effect)
        self.assertEqual(scale_effect("Banner; 12 ;0;90", 1, 3), "Banner; 12 ;0;90")
        self.assertEqual(scale_effect("Scroll up;0;50;70;20", 3, 1), "Scroll up;0;50;70;20")

    def test_direction_kept(self):
        self.assertEqual(scale_effect("Banner;12;1;90", 3, 3), "Banner;4;1;270")
        self.assertEqual(scale_effect("banner;12;1", 3, 3), "banner;4;1")

    def test_missing_and_non_numeric_parameters_stay_as_written(self):
        cases = {"Banner;12": "Banner;4", "Banner;": "Banner;", "Banner;abc;0;90": "Banner;abc;0;270",
                 "Banner;12;0;wide": "Banner;4;0;wide", "Scroll up;0;50": "Scroll up;0;150",
                 "Scroll up;top;50;70": "Scroll up;top;150;23", "Banner;12.6;0;90": "Banner;4;0;270"}
        for effect, expected in cases.items():
            with self.subTest(effect=effect):
                self.assertEqual(scale_effect(effect, 3, 3), expected)

    def test_delay_rounds_to_at_least_one(self):
        for effect, expected in (("Banner;2;0;0", "Banner;1;0;0"), ("Banner;1;0;0", "Banner;1;0;0"),
                                 ("Banner;0", "Banner;1"), ("Scroll up;0;50;1;0", "Scroll up;0;150;1;0")):
            with self.subTest(effect=effect):
                self.assertEqual(scale_effect(effect, 3, 3), expected)

    def test_other_effects_untouched(self):
        for effect in ("", "karaoke", "fx", "#3", "Bannerx;12", "Scroll left;0;50;70"):
            with self.subTest(effect=effect):
                self.assertEqual(scale_effect(effect, 3, 3), effect)
                self.assertFalse(is_scroll_effect(effect))
        self.assertTrue(is_scroll_effect("Banner;12;0;90") and is_scroll_effect(" scroll down;0;9;9"))


class ScrollExport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="scroll-effect-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        styles = T.build_styles(T.FontSet("test", "test", "Microsoft YaHei", "Microsoft YaHei", "Arial"),
                                T.palette("classic"))
        self.template = AssDocument.parse(styles)

    def episode(self, x=640, y=360):
        """A source note file on a (x, y) canvas, its four lines as members of their own groups."""
        folder = self.root / f"{x}x{y}"
        (folder / "in").mkdir(parents=True)
        path = folder / "in" / "notes.ass"
        path.write_text(SOURCE.format(x=x, y=y), encoding="utf-8")
        src = import_source(path, src_id="t1", lang="zh-Hant", lane="translation", episode_dir=folder / "ep")
        doc = Document("E04")
        for i, ev in enumerate(src.events):
            m = Member(f"m_{i}", f"g_{i}", "zh-Hant", "translation", "sign", ev.start, ev.end, style="CN",
                       effect=ev.effect, runs=runs_of_event(src, i))
            doc.members[m.id] = m
            doc.groups.append(Group(m.group, "sign", [m.id]))
        return doc, {"t1": src}, folder / "ep"

    def export(self, doc, sources, folder):
        ass, rep = build_ass(doc, sources, self.template, folder, ExportOptions())
        return [e.effect for e in ass.events if e.kind == "Dialogue"], rep

    def test_source_effects_follow_the_canvas(self):
        doc, sources, folder = self.episode()
        self.assertEqual([source_effect(m, sources) for m in doc.members.values()],
                         ["Banner;12;0;90", "Banner;10;0;90", "Scroll up;0;50;70;20", ""])
        effects, rep = self.export(doc, sources, folder)
        self.assertEqual(effects, CONVERTED)
        self.assertEqual(rep.scroll_effects_scaled, 3)

    def test_same_canvas_keeps_the_field(self):
        doc, sources, folder = self.episode(1920, 1080)
        effects, rep = self.export(doc, sources, folder)
        self.assertEqual(effects, ["Banner;12;0;90", "Banner;10;0;90", "Scroll up;0;50;70;20", ""])
        self.assertEqual(rep.scroll_effects_scaled, 0)

    def test_fields_rewritten_or_set_in_duosub_are_not_converted_twice(self):
        doc, sources, folder = self.episode()
        # 巌窟王 精修八版: the notes were rewritten for 1920 x 1080 in the project file before this release
        doc.members["m_0"].effect, doc.members["m_1"].effect = "Banner;4;0;270", "Banner;3;0;270"
        self.assertFalse(effect_from_source(doc.members["m_0"], sources))
        effects, rep = self.export(doc, sources, folder)
        self.assertEqual(effects, CONVERTED)
        self.assertEqual(rep.scroll_effects_scaled, 1)
        # set in DuoSub, even to the source's own text: written as set (the episode's canvas)
        ed = Editor(doc, sources)
        self.assertEqual(ed.set_effects({"m_2": "Scroll up;0;50;70;20"}), 1)
        self.assertTrue(doc.members["m_2"].extra[EFFECT_OWN])
        self.assertEqual(self.export(doc, sources, folder)[0][2], "Scroll up;0;50;70;20")
        # going back to the source's field converts again; the old project value converts the same way
        self.assertEqual(ed.set_effects({mid: None for mid in doc.members}, "恢复原字幕的特效栏"), 3)
        self.assertEqual(self.export(doc, sources, folder), (CONVERTED, self.export(doc, sources, folder)[1]))
        self.assertEqual(self.export(doc, sources, folder)[1].scroll_effects_scaled, 3)

    def test_editor_sets_clears_and_restores_with_undo(self):
        doc, sources, folder = self.episode()
        ed = Editor(doc, sources)

        def m():
            return doc.members["m_0"]

        self.assertEqual(ed.set_effects({"m_0": "", "m_3": ""}, "去掉滚动特效"), 2)   # m_3: marked as ours
        self.assertEqual((m().effect, m().extra.get(EFFECT_OWN)), ("", True))
        self.assertEqual(self.export(doc, sources, folder)[0][0], "")
        self.assertEqual(ed.set_effects({"m_0": ""}, "去掉滚动特效"), 0)             # no change, no undo step
        self.assertEqual(ed.history.undo().label, "去掉滚动特效")
        self.assertEqual((m().effect, EFFECT_OWN in m().extra), ("Banner;12;0;90", False))
        ed.history.redo()
        self.assertEqual(m().effect, "")
        self.assertEqual(ed.set_effects({"m_0": None}, "恢复原字幕的特效栏"), 1)
        self.assertEqual((m().effect, EFFECT_OWN in m().extra), ("Banner;12;0;90", False))
        self.assertEqual(ed.set_effects({"m_0": None}), 0)
        # a typed line has no source field to go back to
        doc.members["typed"] = Member("typed", "g_0", "zh-Hant", "translation", "sign", 0, 1000,
                                      runs=[Run("自己打的", ins="i_t", b=4)], effect="Banner;5")
        doc.groups[0].members.append("typed")
        self.assertIsNone(source_effect(doc.members["typed"], sources))
        self.assertEqual(ed.set_effects({"typed": None}), 0)
        # the mark is saved with the project and read back
        ed.set_effects({"m_1": "Banner;3;0;270"})
        back = document_from_json(document_to_json(doc))
        self.assertEqual((back.members["m_1"].effect, back.members["m_1"].extra.get(EFFECT_OWN)),
                         ("Banner;3;0;270", True))


class ScrollEffectUI(unittest.TestCase):
    setUpClass = fixtures.ConversionUI.__dict__["setUpClass"]
    _dispose = fixtures.ConversionUI._dispose
    group = fixtures.ConversionUI.group

    def setUp(self):
        fixtures.ConversionUI.setUp(self)
        self.window.player.message = Mock()

    def scrolling(self, gid="a", effect="Banner;12;0;90", start=1000):
        m = self.group(gid, start=start)
        m.effect = effect
        return m

    def test_menu_actions_follow_the_selection(self):
        w = self.window
        self.scrolling("a")
        self.group("b", start=4000)
        actions = w.position_actions
        w.select_group("b")
        w._update_position_actions()
        self.assertFalse(actions["scroll_off"].isEnabled())
        self.assertIn("选中的组没有滚动特效", actions["scroll_off"].text())
        self.assertFalse(actions["effect_restore"].isEnabled())
        self.assertTrue(actions["effect"].isEnabled())
        w.select_group("a")
        w._update_position_actions()
        self.assertTrue(actions["scroll_off"].isEnabled())
        actions["scroll_off"].trigger()
        self.assertEqual(self.doc.members["m_a"].effect, "")
        self.assertEqual(w.statusBar().currentMessage(), "去掉滚动特效：1 行（Ctrl+Z 撤销）")
        self.session.editor.history.undo()
        self.assertEqual(self.session.doc.members["m_a"].effect, "Banner;12;0;90")

    def test_setting_a_position_on_a_scrolling_line_says_it_does_nothing(self):
        w = self.window
        self.scrolling("a")
        w._scroll_hint(["m_a"])
        self.assertEqual(w.statusBar().currentMessage(),
                         "这一行有滚动特效，位置和对齐点不起作用：先「去掉滚动特效」（位置栏「滚动特效 ▾」或「字幕 → 位置」）")
        w.statusBar().clearMessage()
        self.group("b", start=4000)
        w._scroll_hint(["m_b"])
        self.assertEqual(w.statusBar().currentMessage(), "")

    def test_position_bar_shows_scrolling_lines(self):
        bar = self.window.editor.position
        bar.show_anchor({"x": 960, "y": 40, "an": 8})
        bar.show_scroll("Banner;4;0;270")
        self.assertFalse(bar.scroll.isHidden())
        self.assertIn("Banner;4;0;270", bar.scroll.toolTip())
        requested = []
        bar.actionRequested.connect(requested.append)
        for action in bar.scroll.menu().actions():
            action.trigger()
        self.assertEqual(requested, ["scroll_off", "effect", "effect_restore"])
        bar.show_anchor(None)
        self.assertTrue(bar.scroll.isHidden())

    def test_effect_dialog(self):
        from subkit_app.views.effect_dialog import EffectDialog, EffectRow

        rows = [EffectRow("m_a", "翻译：注：一条很长", "Banner;4;0;270", "Banner;12;0;90", "640×360"),
                EffectRow("m_b", "原声：台词", "", None)]
        dialog = EffectDialog(rows, "1920×1080")
        try:
            self.assertEqual(dialog.help_anchor, "scroll-effect")
            dialog.edits["m_a"].setText(" Banner;6;0;270 ")
            dialog.apply_button.click()
            self.assertEqual(dialog.changes, {"m_a": "Banner;6;0;270"})
            dialog.restore_button.click()
            self.assertEqual(dialog.changes, {"m_a": None})
        finally:
            dialog.deleteLater()
        dialog = EffectDialog([rows[1]], "1920×1080")
        try:
            self.assertFalse(dialog.restore_button.isEnabled())
        finally:
            dialog.deleteLater()


if __name__ == "__main__":
    unittest.main()
