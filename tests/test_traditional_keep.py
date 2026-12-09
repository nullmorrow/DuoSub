"""Traditional display of Chinese that already is Traditional keeps its characters (巌窟王, 2026-12-02).

OpenCC's s2* conversions take their input as Simplified: run over the 漫游 fansub's Traditional text they swapped
regional variants (這裏 → 這裡, 癡 → 痴) and broke words (襯托 → 襯託, 懷念 → 懷唸).  Each Chinese source and line is
now told apart by its characters: already-Traditional lines keep theirs (only Simplified words typed into them
change), Simplified lines convert as before, and the Simplified direction is untouched.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from opencc import OpenCC

from subkit import templates as T
from subkit.ass.document import AssDocument
from subkit.ass.text import VisibleText
from subkit.core import karaoke as kara
from subkit.core.display import DisplayRules, display_name, display_text, document_scripts, text_script
from subkit.core.export import ExportOptions, build_ass
from subkit.core.ops import Editor
from subkit.core.workspace import Project
from subkit.model.document import Document, Group, Member, Run
from tests.test_karaoke_fx import ktv_fixture

# Lines of the 巌窟王 Traditional source that the former conversion changed (repo-neutral copies of the text).
TRADITIONAL = ("Luna：羅馬的月神，這裏指月面都市", "為你癡迷為你魅惑", "為襯托我國的美麗", "要干的話就對著我來",
               "這是只屬於你和我的秘密", "漫游字幕組", "懷念", "玩忽職守", "看台空位", "易受污染", "傭人已經全解雇了")


def rules(direction="traditional", variant="tw", phrases=False, source="auto"):
    return DisplayRules.from_settings({"display": {"zh_script": direction,
        "zh_traditional": {"variant": variant, "phrases": phrases, "from": source}}})


def doc_of(*texts, lang="zh-Hant", source=True):
    """One dialogue group per text; the runs come from source t1 (or are typed in DuoSub)."""
    doc = Document("E1")
    for i, text in enumerate(texts):
        run = Run(text, src="t1", e=i, a=0, b=len(text)) if source else Run(text, ins=f"i_{i}", b=len(text))
        m = Member(f"m_{i}", f"g_{i}", lang, "translation", "dialogue", i * 3000, i * 3000 + 2000, layer=1,
                   style="CN", runs=[run])
        doc.members[m.id] = m
        doc.groups.append(Group(f"g_{i}", members=[m.id]))
    return doc


class TraditionalKeep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zh-keep-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.styles = T.build_styles(T.FontSet("test", "test", "Microsoft YaHei", "Microsoft YaHei", "Arial",
                                              pinyin_font="Arial"), T.palette("classic"))
        self.template = AssDocument.parse(self.styles)

    def export(self, doc, display):
        return build_ass(doc, {}, self.template, self.path, ExportOptions(display=display))

    def texts(self, doc, display):
        ass, rep = self.export(doc, display)
        return [VisibleText(e.text).text for e in ass.events], rep

    def test_traditional_text_keeps_its_characters(self):
        for variant in ("tw", "hk", "std"):
            for phrases in (False, True):
                with self.subTest(variant=variant, phrases=phrases):
                    shown, rep = self.texts(doc_of(*TRADITIONAL), rules(variant=variant, phrases=phrases))
                    self.assertEqual(shown, list(TRADITIONAL))
                    self.assertEqual((rep.zh_lines, rep.zh_kept), (0, len(TRADITIONAL)))
        # what the former conversion made of the same lines
        old, _ = self.texts(doc_of(*TRADITIONAL), rules(source="simplified"))
        self.assertEqual(old[:3], ["Luna：羅馬的月神，這裡指月面都市", "為你痴迷為你魅惑", "為襯託我國的美麗"])

    def test_simplified_text_converts_as_before(self):
        lines = ("这里是我们的家", "为了你", "说什么都没用")
        for lang in ("zh-Hans", "zh-Hant"):          # a Simplified file imported under 繁中 converts too
            with self.subTest(lang=lang):
                shown, rep = self.texts(doc_of(*lines, lang=lang), rules())
                self.assertEqual(shown, [OpenCC("s2tw").convert(t) for t in lines])
                self.assertEqual((rep.zh_lines, rep.zh_kept), (3, 0))

    def test_a_line_without_telling_characters_follows_its_source(self):
        simplified = doc_of("我们走吧", "这是什么", "哪里", "然后", lang="zh-Hant")
        traditional = doc_of("我們走吧", "這是什麼", "哪里", "然后", lang="zh-Hans")
        self.assertEqual(dict(document_scripts(simplified)), {"": "zh-Hans", "t1": "zh-Hans"})
        self.assertEqual(dict(document_scripts(traditional)), {"": "zh-Hant", "t1": "zh-Hant"})
        self.assertEqual(self.texts(simplified, rules())[0][2:], ["哪裡", "然後"])
        self.assertEqual(self.texts(traditional, rules())[0][2:], ["哪里", "然后"])
        # typed lines (no source) follow the whole document; with nothing to go by, the language tag decides
        self.assertEqual(self.texts(doc_of("這是什麼", "然后", source=False, lang="zh-Hans"), rules())[0][1], "然后")
        for lang, shown in (("zh-Hans", "然後"), ("zh-Hant", "然后")):
            self.assertEqual(self.texts(doc_of("然后", lang=lang), rules())[0], [shown])

    def test_simplified_words_typed_into_traditional_lines_still_convert(self):
        cases = {"這裏有你们": "這裏有你們", "这里是軟體": "這裡是軟體", "摩訶钵特摩": "摩訶缽特摩",
                 "蠻横又任性": "蠻橫又任性", "這裡是軟體與资讯": "這裡是軟體與資訊"}
        for line, shown in cases.items():
            with self.subTest(line=line):
                self.assertEqual(self.texts(doc_of("我們這裏", line), rules())[0][1], shown)
        # characters Traditional text uses too are never taken for Simplified ones
        for line in ("倒霉", "有栖川學姊", "解雇", "凄慘", "低洼", "說什麽", "并將其擊潰", "白痴"):
            with self.subTest(line=line):
                self.assertNotEqual(text_script(line), "zh-Hans")
                self.assertEqual(self.texts(doc_of("我們這裏", line), rules())[0][1], line)

    def test_simplified_direction_is_unchanged(self):
        lines = (*TRADITIONAL, "这里是我们的家", "這裏有你们")
        for variant, phrases, config in (("tw", False, "tw2s"), ("tw", True, "tw2sp"), ("hk", False, "hk2s"),
                                         ("std", False, "t2s")):
            with self.subTest(variant=variant, phrases=phrases):
                shown, rep = self.texts(doc_of(*lines), rules("simplified", variant, phrases))
                self.assertEqual(shown, [OpenCC(config).convert(t) for t in lines])
                self.assertEqual(rep.zh_kept, 0)

    def test_explicit_options(self):
        doc = doc_of("為你癡迷", "这里", "然后", lang="zh-Hans")
        self.assertEqual(self.texts(doc, rules(source="simplified"))[0], ["為你痴迷", "這裡", "然後"])
        # all taken as Traditional: characters kept, Simplified words inside still converted
        shown, rep = self.texts(doc, rules(source="traditional"))
        self.assertEqual((shown, rep.zh_kept), (["為你癡迷", "這裡", "然后"], 3))
        self.assertEqual(rules(source="nonsense").zh_traditional_from, "auto")
        self.assertEqual(DisplayRules().zh_traditional_from, "auto")

    def test_boundaries_stay_one_for_one(self):
        keep = rules()
        self.assertEqual(display_text("為你们癡迷", keep, True), ("為你們癡迷", [0, 1, 2, 3, 4, 5]))
        text = r"{\i1}這裏{@Raw=这里}你们"
        self.assertEqual(display_text(text, keep, True), (r"{\i1}這裏{@Raw=这里}你們", list(range(7))))
        phrases = rules(phrases=True)
        self.assertEqual(display_text("这里是軟體", phrases, True), ("這裡是軟體", [0, 1, 2, 3, 4, 5]))

    def test_karaoke_sweeps_the_same_characters(self):
        doc, template = ktv_fixture(starts=(1000,))
        cn = doc.members["CN_0"]
        cn.lang, cn.runs = "zh-Hant", [Run("為你们癡迷", ins="CN_0", b=5)]
        ed = Editor(doc, {})
        beats = kara.derive(doc, cn)
        for k, b in enumerate(beats):
            b.t0, b.t1, b.by = 1000 + k * 240, 1240 + k * 240, "tap"
        ed.set_karaoke("CN_0", beats, state="confirmed", effect={"preset": "kf"})

        def song(display):
            ass, _ = build_ass(doc, {}, template, Path(os.environ["TEMP"]), ExportOptions(display=display))
            return next(e.text for e in ass.events if e.style == "OP.CN")

        off, shown = song(DisplayRules()), song(rules())
        self.assertIn(r"{\kf24}們", shown)
        self.assertEqual(shown.replace("們", "们"), off)

    def test_speaker_names_and_review_packet_follow_the_lines(self):
        doc = doc_of("我們這裏", "看台空位")
        m = doc.members["m_1"]
        m.speaker = {"label": "裏奈"}
        self.assertEqual(display_name(m, rules().for_document(doc)), "裏奈")
        self.assertEqual(display_name(m, rules(source="simplified")), "裡奈")
        from subkit.core.review import build_packet

        _md, jl = build_packet(doc, episode="E1", trans_lang="zh-Hant", display=rules())
        self.assertIn("看台空位", jl)
        self.assertNotIn("看臺", jl)


class TraditionalKeepMenu(unittest.TestCase):
    def test_menu_saves_the_choice_with_the_project(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication
        from subkit_app import mainwindow as mw
        from tests.test_convert_ui import PlayerDouble

        app = QApplication.instance() or QApplication([])
        tmp = tempfile.TemporaryDirectory(prefix="zh-keep-ui-")
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        styles = T.build_styles(T.FontSet("test", "test", "Microsoft YaHei", "Microsoft YaHei", "Arial"),
                                T.palette("classic"))
        project = Project.create(path / "project", "繁体", template_text=styles)
        episode = project.add_episode("E1")
        episode.document = doc_of("為你癡迷", source=False)
        settings = QSettings(str(path / "settings.ini"), QSettings.Format.IniFormat)
        with patch.object(mw, "MpvWidget", PlayerDouble), patch.object(mw, "QSettings", return_value=settings), \
                patch.object(mw.MainWindow, "_open_last", Mock()):
            window = mw.MainWindow()
        window.project = project
        try:
            actions = window.traditional_from_actions
            self.assertEqual([a.text() for a in actions.values()],
                             ["已是繁体的行保持原字（默认）", "中文都当作繁体，保持原字", "中文都当作简体，全部转换"])
            self.assertTrue(actions["auto"].isChecked())
            self.assertIn("裏", actions["auto"].toolTip())
            actions["simplified"].trigger()
            self.assertEqual(Project.open(project.root).settings()["display"]["zh_traditional"]["from"], "simplified")
            ass, _ = episode.build_export(zh_direction="traditional")
            self.assertEqual(VisibleText(ass.events[0].text).text, "為你痴迷")
            actions["auto"].trigger()
            self.assertTrue(actions["auto"].isChecked() and not actions["simplified"].isChecked())
            ass, rep = episode.build_export(zh_direction="traditional")
            self.assertEqual((VisibleText(ass.events[0].text).text, rep.zh_kept), ("為你癡迷", 1))
            lines = window._export_report_lines(rep, Mock(ran=False, error="未检查"))
            self.assertIn("中文显示为繁体：0 行（台湾用字）；1 行原文已是繁体，保持原字", lines)
        finally:
            window.close()
            window.deleteLater()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
