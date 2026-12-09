"""Lyric lines can leave out the source subtitle's own effect tags in preview and export (巌窟王 OP, 2026-12-02).

The fansub's English OP carries a glow block before every word, timed to its old \\K beats.  With the switch on
the line renders only DuoSub's karaoke, fade and style; the source runs themselves never change.
"""
from __future__ import annotations

import copy
import os
import unittest
from pathlib import Path

from subkit.ass.text import tokenize
from subkit.core import karaoke as kara
from subkit.core.export import ExportCache, ExportOptions, build_ass
from subkit.core.ops import Editor
from subkit.core.render_origin import SOURCE_TAGS_OFF, has_source_tags, rendered_runs
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import document_from_json, document_to_json
from subkit.model.source import Source, SourceEvent
from subkit.model.validate import validate
from tests import test_convert_ui as fixtures
from tests.test_karaoke_fx import ktv_fixture

# One OP line as the fansub wrote it: a glow block before each word, the space after "and" behind its own block.
SOURCE = (r"{\fad(200,0)\r\be1\t(0,250,\4a&H50&)\K47}I {\r\be1\t(470,900,\4a&H80&)\K77}and"
          r"{\r\be1\t(1240,1500,\4a&H80&)\K25} {\r\be1\t(1490,1900,\4a&H80&)\pos(480,40)\K84}trust")


def source_runs(text, event=0):
    return [Run(t.raw, "tag" if t.kind in ("tags", "comment") else "text", src="t1", e=event, a=t.start, b=t.end)
            for t in tokenize(text)]


def op_line(fade=r"\fad(120,120)"):
    """S01E24-like song group: the English original from the source, a typed translation, beats re-timed."""
    doc = Document("E24", groups=[Group("g", "song", ["jp", "cn"])])
    doc.members["jp"] = Member("jp", "g", "en", "original", "song", 19250, 21500, style="OP.JP",
                               runs=source_runs(SOURCE))
    doc.members["cn"] = Member("cn", "g", "zh-Hant", "translation", "song", 19250, 21500, style="OP.CN",
                               runs=[Run("相信我", ins="i_cn", b=3)])
    if fade:
        doc.members["jp"].overrides["raw"] = fade
    ed = Editor(doc, {})
    beats = kara.derive(doc, doc.members["jp"], "word")
    t = 19250
    for b, cs in zip(beats, (47, 102, 84)):              # the re-aligned beats: "and " is 102 cs, not 77 + 25
        b.t0, b.t1, b.by, t = t, t + cs * 10, "tap", t + cs * 10
    ed.set_karaoke("jp", beats, unit="word", state="confirmed", effect={"preset": "kf"})
    return doc, ed


TEMPLATE = ktv_fixture()[1]


def export(doc, cache=None):
    ass, _report = build_ass(doc, {}, TEMPLATE, Path(os.environ["TEMP"]), ExportOptions(playres=(960, 540)),
                             cache=cache)
    return ass


def song_texts(doc, cache=None):
    return {e.style: e.text for e in export(doc, cache).events if e.style in ("OP.JP", "OP.CN")}


class SourceTagsOff(unittest.TestCase):
    def test_export_renders_the_beats_without_source_tags(self):
        doc, ed = op_line()
        before = song_texts(doc)
        self.assertIn(r"{\kf77}and{\r\be1", before["OP.JP"])          # today: the block cuts "and " in two
        self.assertEqual(ed.set_source_tags_off(["jp", "cn"], True), 1)  # the typed translation has no source tags
        after = song_texts(doc)
        self.assertEqual(after["OP.JP"], r"{\fad(120,120)}{\kf47}I {\kf102}and {\kf84}trust")
        self.assertEqual(after["OP.CN"], before["OP.CN"])
        for gone in (r"\be1", r"\t(", r"\r", r"\pos(480,40)", r"\fad(200,0)"):
            self.assertNotIn(gone, after["OP.JP"])

    def test_fade_and_position_come_from_the_line_and_style(self):
        doc, ed = op_line(fade="")
        self.assertEqual(ed.song_fade(["g"]), ((200, 0), False))        # the source's fade, from its first block
        ed.set_source_tags_off(["jp"], True)
        self.assertEqual(ed.song_fade(["g"]), (None, False))
        self.assertEqual(song_texts(doc)["OP.JP"], r"{\kf47}I {\kf102}and {\kf84}trust")
        self.assertEqual(ed.set_song_fade(["g"], (150, 150)), 2)
        self.assertTrue(song_texts(doc)["OP.JP"].startswith(r"{\fad(150,150)}{\kf47}I "))

    def test_switching_back_is_byte_identical_and_keeps_the_runs(self):
        doc, ed = op_line()
        runs = copy.deepcopy(doc.members["jp"].runs)
        before = export(doc).serialize()
        ed.set_source_tags_off(["jp"], True)
        self.assertEqual(doc.members["jp"].runs, runs)
        self.assertNotEqual(export(doc).serialize(), before)
        self.assertEqual(ed.set_source_tags_off(["jp"], False), 1)
        self.assertNotIn(SOURCE_TAGS_OFF, doc.members["jp"].extra)
        self.assertEqual(doc.members["jp"].runs, runs)
        self.assertEqual(export(doc).serialize(), before)

    def test_one_undo_step_for_all_lines(self):
        doc, ed = op_line()
        doc.groups.append(Group("h", "song", ["jp2"]))
        doc.members["jp2"] = Member("jp2", "h", "en", "original", "song", 22000, 24000, style="OP.JP",
                                    runs=source_runs(r"{\r\be1\K40}me", event=1))
        doc.structure_changed()
        self.assertEqual(ed.set_source_tags_off(["jp", "jp2", "jp", "cn", "missing"], True), 2)
        self.assertEqual(ed.set_source_tags_off(["jp", "jp2"], True), 0)              # nothing to change
        self.assertEqual(ed.history.undo().label, "不用原字幕特效")
        self.assertFalse(any(SOURCE_TAGS_OFF in m.extra for m in doc.members.values()))
        ed.history.redo()
        self.assertEqual({m.id for m in doc.members.values() if m.extra.get(SOURCE_TAGS_OFF)}, {"jp", "jp2"})
        self.assertEqual(ed.set_source_tags_off(["jp", "jp2"], False), 2)
        self.assertEqual(ed.history.undo().label, "恢复原字幕特效")
        self.assertEqual({m.id for m in doc.members.values() if m.extra.get(SOURCE_TAGS_OFF)}, {"jp", "jp2"})

    def test_document_round_trip(self):
        doc, ed = op_line()
        ed.set_source_tags_off(["jp"], True)
        data = document_to_json(doc)
        self.assertEqual(data["format"], document_to_json(op_line()[0])["format"])   # no format version change
        loaded = document_from_json(copy.deepcopy(data))
        self.assertIs(loaded.members["jp"].extra.get(SOURCE_TAGS_OFF), True)
        self.assertNotIn(SOURCE_TAGS_OFF, loaded.members["cn"].extra)
        self.assertEqual(loaded.members["jp"].runs, doc.members["jp"].runs)
        self.assertEqual(document_to_json(loaded), data)
        self.assertEqual(len(validate(loaded, {}).errors), len(validate(op_line()[0], {}).errors))  # flag adds none
        self.assertEqual(song_texts(loaded)["OP.JP"], r"{\fad(120,120)}{\kf47}I {\kf102}and {\kf84}trust")

    def test_dropped_tags_are_only_the_source_ones(self):
        m = Member("m", "g", "ja", "original", "song", 0, 1000, style="OP.JP",
                   runs=source_runs(r"{\r\be1\K20}うた") + [Run(r"{\i1}", "tag", ins="i_typed", b=5),
                                                           Run("{@Raw=", "tag", src="t1", e=0, a=9, b=9),
                                                           Run("ね", ins="i_ne", b=1), Run("}", "tag", src="t1", e=0)])
        self.assertTrue(has_source_tags(m))
        self.assertIs(rendered_runs(m), m.runs)                                     # default: unchanged
        m.extra[SOURCE_TAGS_OFF] = True
        self.assertEqual([r.text for r in rendered_runs(m)], ["うた", r"{\i1}", "{@Raw=", "ね", "}"])
        typed = Member("t", "g", "ja", "original", "song", 0, 1000, runs=[Run(r"{\b1}", "tag", ins="i_b", b=5)])
        self.assertFalse(has_source_tags(typed))
        self.assertEqual(Editor(Document("x"), {}).set_source_tags_off([], True), 0)

    def test_export_cache_follows_the_switch(self):
        doc, ed = op_line()
        cache = ExportCache()
        before = song_texts(doc, cache)
        ed.set_source_tags_off(["jp"], True)
        self.assertEqual(song_texts(doc, cache), song_texts(doc))
        self.assertNotEqual(song_texts(doc, cache), before)
        ed.history.undo()
        self.assertEqual(song_texts(doc, cache), before)


class SourceTagsMenuUI(unittest.TestCase):
    """「更多 ▾ → 歌词 → 不用原字幕特效 ▸ / 恢复原字幕特效 ▸」 (offscreen Qt, player double)."""

    setUpClass = fixtures.ConversionUI.__dict__["setUpClass"]
    _dispose = fixtures.ConversionUI._dispose
    group = fixtures.ConversionUI.group

    def setUp(self):
        fixtures.ConversionUI.setUp(self)
        self.project.pinyin_mode = "off"
        self.episode.sources["t1"] = Source("t1", "ja", "original", "ass", "op.ass", "", "", 0, "utf-8", "lf", events=[
            SourceEvent(i, "Dialogue", start, start + 2300, r"{\r\be1\K20}うた") for i, start in enumerate((1000, 4000))])
        self.window.source.set_data(self.doc, self.episode.sources)
        for i, (gid, start) in enumerate((("a", 1000), ("b", 4000))):
            self.group(gid, kind="song", start=start)
            jp = Member("jp_" + gid, gid, "ja", "original", "song", start, start + 2300, style="OP.JP",
                        runs=source_runs(r"{\r\be1\K20}うた", event=i))
            self.doc.members[jp.id] = jp
            self.doc.groups[-1].members.insert(0, jp.id)
        self.doc.structure_changed()
        self.window.model.reset()
        self.window.select_group("a")

    def flagged(self):
        return {m.id for m in self.doc.members.values() if m.extra.get(SOURCE_TAGS_OFF)}

    def test_menus_switch_a_line_and_the_whole_song(self):
        w = self.window
        panel = w.wave_panel
        w._refresh_redistribute_menu()
        self.assertEqual([m.title() for m in panel.lyrics_menu.findChildren(type(panel.lyrics_menu))
                          if "原字幕特效" in m.title()], ["不用原字幕特效", "恢复原字幕特效"])
        off, on = panel.scope_actions["source_tags_off"], panel.scope_actions["source_tags_on"]
        self.assertTrue(off["line"].isEnabled() and off["song"].isEnabled())
        self.assertFalse(off["selected"].isEnabled())                     # needs two selected songs
        self.assertEqual(on["song"].text(), "整首歌（没有关掉的原字幕特效）")
        self.assertEqual(w.action_hub.registry.lookup("k.source_tags_off_song").text, "整首歌")
        w._k_action("source_tags_off:line")
        self.assertEqual(self.flagged(), {"jp_a"})
        self.assertIn("不用原字幕特效：1 行", w.statusBar().currentMessage())
        w._k_action("source_tags_off:song")
        self.assertEqual(self.flagged(), {"jp_a", "jp_b"})
        w._refresh_redistribute_menu()
        self.assertEqual(off["song"].text(), "整首歌（没有原字幕特效）")
        self.assertFalse(off["line"].isEnabled())
        self.assertTrue(on["song"].isEnabled())
        w._k_action("source_tags_on:song")
        self.assertEqual(self.flagged(), set())
        self.assertIn("恢复原字幕特效：2 行", w.statusBar().currentMessage())
        self.session.editor.history.undo()
        self.assertEqual(self.flagged(), {"jp_a", "jp_b"})
        self.assertTrue(all(len(m.runs) == 2 for m in self.doc.members.values() if m.id.startswith("jp_")))


if __name__ == "__main__":
    unittest.main()
