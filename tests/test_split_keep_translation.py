"""Dialogue split keeps translation text, source identities and outer timing edges."""

import copy
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from subkit.core.ops import Editor
from subkit.model.document import Annotation, Comment, Document, Group, Member, Run
from subkit.model.serialize import document_to_json, load_document, save_document
from subkit.model.source import Source, SourceEvent
from subkit.model.validate import validate


E07_JP = "えっ？　自分は　今夜の自分を　抑えられそうにありません。"
E07_CN = "在下… 今晚似乎無法控制自己"
NO_SPLIT = "光标在句首或句尾，没有可拆的地方"


def snapshot(doc):
    data = copy.deepcopy(document_to_json(doc))
    data.pop("revision", None)
    return data


def times(member):
    return member.start, member.end


def lane(doc, gid, name):
    return [m for m in doc.members_of(doc.group(gid)) if m.lane == name]


class SplitKeepTranslation(unittest.TestCase):
    def make(self, jp="あい うえ", *, start=1000, end=3000, lang="ja", kind="dialogue",
             translations=None, confirmed=False):
        group = Group("g", kind, state="confirmed" if confirmed else "auto")
        doc = Document("E1", groups=[group])
        if translations is None:
            translations = [("zh-Hant", "這一行是譯文", start, end)]
        for i, (lang_cn, text, a, b) in enumerate(translations):
            mid = f"cn{i}"
            doc.members[mid] = Member(mid, "g", lang_cn, "translation", kind, a, b,
                                      runs=[Run(text, ins="i_" + mid, b=len(text))])
            group.members.append(mid)
        if jp is not None:
            doc.members["jp"] = Member("jp", "g", lang, "original", kind, start, end,
                                       runs=[Run(jp, ins="i_jp", b=len(jp))])
            group.members.append("jp")
        return doc, Editor(doc, {})

    def e07(self):
        doc, ed = self.make(E07_JP, start=252498, end=259332,
                            translations=[("zh-Hant", E07_CN, 252498, 259332)])
        for mid, sid in (("jp", "o1"), ("cn0", "t1")):
            member = doc.members[mid]
            text = member.text
            ed.sources[sid] = Source(sid, member.lang, member.lane, "srt", "", f"{sid}.srt",
                                     "", 0, "utf-8", "crlf",
                                     events=[SourceEvent(0, "Dialogue", member.start, member.end, text)])
            member.runs = [Run(text, src=sid, e=0, b=len(text))]
            member.extra = {"time_src": {"start": "tool", "end": "tool"}, "time_manual": True}
        pos = 0
        for i, (base, reading) in enumerate((("自分", "じぶん"), ("今夜", "こんや"),
                                             ("自分", "じぶん"), ("抑", "おさ"))):
            pos = E07_JP.index(base, pos)
            aid = f"a{i}"
            doc.annotations[aid] = Annotation(aid, "ruby", "jp", [{"src": "o1", "e": 0, "a": pos,
                                              "b": pos + len(base)}], base, reading,
                                              parts=[[0, len(base), reading]])
            pos += len(base)
        return doc, ed

    def test_e07_proportional_cut_preserves_ledger_ruby_and_provenance(self):
        doc, ed = self.e07()
        original = doc.members["cn0"]
        before_ids = list(original.identities())
        gid = ed.split("g", jp_at=4, translations="copy")
        cn_head, jp_head = doc.members_of(doc.group("g"))
        cn_tail, jp_tail = doc.members_of(doc.group(gid))
        self.assertEqual((jp_head.text, jp_tail.text), ("えっ？", E07_JP[4:]))
        self.assertEqual((cn_head.text, cn_tail.text), (E07_CN, E07_CN))
        self.assertIs(cn_tail, original)
        self.assertEqual(list(cn_tail.identities()), before_ids)
        self.assertIsNone(cn_head.runs[0].src)
        self.assertTrue(cn_head.runs[0].ins.startswith("i_"))
        self.assertEqual((cn_head.runs[0].render_src, cn_head.runs[0].render_e), ("t1", 0))
        cut = 253004  # 252498 + round(6834 * 2 / (2 + 25))
        for member in (cn_head, jp_head):
            self.assertEqual(times(member), (252498, cut))
            self.assertEqual(member.extra, {"time_src": {"start": "tool"}, "time_manual": True})
        for member in (cn_tail, jp_tail):
            self.assertEqual(times(member), (cut, 259332))
            self.assertEqual(member.extra, {"time_src": {"end": "tool"}, "time_manual": True})
        self.assertCountEqual([a.text for a in doc.annotations.values()], ["じぶん", "こんや", "じぶん", "おさ"])
        self.assertEqual({a.member for a in doc.annotations.values()}, {jp_tail.id})
        self.assertTrue(validate(doc, ed.sources).ok)

    def test_tie_and_heavier_head_keep_original_translation(self):
        for jp, cut in (("あい うえ", 3), ("あいう え", 4)):
            with self.subTest(jp=jp):
                doc, ed = self.make(jp)
                gid = ed.split("g", jp_at=cut, translations="copy")
                self.assertEqual(lane(doc, "g", "translation")[0].id, "cn0")
                self.assertNotEqual(lane(doc, gid, "translation")[0].runs[0].ins, "i_cn0")

    def test_translation_own_outer_times_and_fallback(self):
        for a, b, expected in ((252740, 259350, ((252740, 253004), (253004, 259350))),
                                  (254000, 259350, ((252498, 253004), (253004, 259350))),
                                  (252740, 253004, ((252740, 253004), (253004, 259332)))):
            with self.subTest(start=a, end=b):
                doc, ed = self.e07()
                doc.members["cn0"].start, doc.members["cn0"].end = a, b
                gid = ed.split("g", jp_at=4, translations="copy")
                self.assertEqual(tuple(times(lane(doc, g, "translation")[0]) for g in ("g", gid)), expected)

    def test_single_translations_in_two_languages_are_each_copied(self):
        translations = [("zh-Hant", "中", 1000, 3000), ("en", "English", 1000, 3000)]
        doc, ed = self.make(translations=translations)
        gid = ed.split("g", jp_at=3, translations="copy")
        for group in ("g", gid):
            self.assertEqual([(m.lang, m.text) for m in lane(doc, group, "translation")],
                             [("zh-Hant", "中"), ("en", "English")])

    def test_multiline_language_preserves_order_and_moved_time_sources(self):
        translations = [("zh-Hant", "一", 1000, 1100), ("en", "English", 1000, 3000),
                        ("zh-Hant", "二", 1100, 2200), ("zh-Hant", "三", 2200, 3000),
                        ("en", "Comment", 1500, 2600)]
        doc, ed = self.make(translations=translations)
        doc.members["cn4"].role = "comment"
        doc.members["cn2"].extra = {"time_src": {"start": "tool", "end": "manual"}, "time_manual": True}
        original_extra = copy.deepcopy(doc.members["cn2"].extra)
        gid = ed.split("g", jp_at=3, translations="copy")
        self.assertEqual([m.id for m in lane(doc, "g", "translation")], ["cn0", "cn1", "cn4"])
        self.assertEqual([m.text for m in lane(doc, gid, "translation")], ["English", "二", "三"])
        self.assertEqual([m.id for m in lane(doc, gid, "translation")[1:]], ["cn2", "cn3"])
        self.assertEqual(times(doc.members["jp"]), (1000, 1100))
        self.assertEqual(times(lane(doc, gid, "original")[0]), (1100, 3000))
        self.assertEqual(times(doc.members["cn2"]), (1100, 2200))
        self.assertEqual(doc.members["cn2"].extra, original_extra)

    def test_manual_provenance_in_legacy_or_confirmed_group(self):
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                doc, ed = self.make(confirmed=confirmed)
                for member in doc.members.values():
                    member.extra["time_manual"] = not confirmed
                if confirmed:
                    doc.members["cn0"].extra["time_src"] = {"start": "tool"}
                gid = ed.split("g", jp_at=3, translations="copy")
                for g, edge in (("g", "start"), (gid, "end")):
                    self.assertEqual(doc.group(g).state, "auto")
                    for member in doc.members_of(doc.group(g)):
                        source = "tool" if confirmed and edge == "start" and member.id == "cn0" else "manual"
                        self.assertEqual(member.extra, {"time_src": {edge: source}, "time_manual": not confirmed})

    def test_explicitly_unprotected_edge_does_not_revive_legacy_manual(self):
        doc, ed = self.make()
        doc.members["jp"].extra = {"time_src": {"start": "tool"}, "time_manual": True, "custom": {"a": 1}}
        gid = ed.split("g", jp_at=3)
        self.assertEqual(doc.members["jp"].extra, {"time_src": {"start": "tool"}, "time_manual": True,
                                                   "custom": {"a": 1}})
        self.assertEqual(lane(doc, gid, "original")[0].extra, {"time_src": {}, "time_manual": True})

    def assert_refused(self, doc, ed, message, **kwargs):
        before = copy.deepcopy(document_to_json(doc))
        with self.assertRaisesRegex(ValueError, f"^{message}$"):
            ed.split("g", **kwargs)
        self.assertEqual(ed.history.done, [])
        self.assertEqual(document_to_json(doc), before)

    def test_sentence_edges_and_missing_original_are_refused(self):
        for jp, at in (("あい", None), ("あい", 0), ("あい", 2), ("あい　 ", 2), (None, 1)):
            with self.subTest(jp=jp, at=at):
                doc, ed = self.make(jp)
                self.assert_refused(doc, ed, NO_SPLIT, jp_at=at, translations="copy")

    def test_short_refusal_and_proportional_clamp(self):
        for duration in (0, 1):
            doc, ed = self.make(end=1000 + duration)
            self.assert_refused(doc, ed, "这一组太短，没法拆成两段", jp_at=1)
        for duration, head in ((2, 1), (3, 1), (300, 150), (400, 200), (1000, 200)):
            with self.subTest(duration=duration):
                doc, ed = self.make("あ" * 10, end=1000 + duration)
                gid = ed.split("g", jp_at=1, translations="copy")
                self.assertEqual(times(doc.members["jp"]), (1000, 1000 + head))
                self.assertEqual(times(lane(doc, gid, "original")[0]), (1000 + head, 1000 + duration))

    def test_song_translation_stays_in_head(self):
        doc, ed = self.make(kind="song")
        gid = ed.split("g", jp_at=3, translations="copy")
        self.assertEqual(doc.group(gid).kind, "song")
        self.assertEqual([m.id for m in lane(doc, "g", "translation")], ["cn0"])
        self.assertEqual(lane(doc, gid, "translation"), [])
        self.assertEqual(times(lane(doc, gid, "original")[0]), (2000, 3000))

    def test_legacy_distribution_without_an_interior_start_uses_ratio(self):
        for index, start in ((2, 1000), (0, 1000), (0, 3000), (0, 3500)):
            with self.subTest(index=index, start=start):
                doc, ed = self.make(translations=[("zh-Hant", "譯文", start, 4000)])
                gid = ed.split("g", jp_at=3, cn_member_index=index)
                self.assertEqual(times(lane(doc, gid, "original")[0]), (2000, 3000))
                self.assertEqual([m.id for m in lane(doc, gid, "translation")], ["cn0"] if index == 0 else [])

    def test_explicit_translation_cut_takes_precedence_and_preserves_provenance(self):
        for jp, at in ((None, None), ("あいうえ", 1)):
            with self.subTest(jp=jp):
                doc, ed = self.make(jp, translations=[("zh-Hant", "前末", 1100, 2700)])
                doc.members["cn0"].extra = {"time_src": {"start": "tool", "end": "manual"}}
                gid = ed.split("g", jp_at=at, cn_at=1, translations="copy")
                cn_head, cn_tail = doc.members["cn0"], lane(doc, gid, "translation")[0]
                self.assertEqual((cn_head.text, cn_tail.text), ("前", "末"))
                self.assertEqual((times(cn_head), times(cn_tail)), ((1100, 1900), (1900, 2700)))
                self.assertEqual(cn_head.extra, {"time_src": {"start": "tool"}})
                self.assertEqual(cn_tail.extra, {"time_src": {"end": "manual"}})
                self.assertEqual(cn_tail.runs[0].identity(0), ("i", "i_cn0", 1))
                if jp:
                    self.assertEqual(times(doc.members["jp"]), (1000, 1900))

    def test_non_japanese_and_unread_text_weights(self):
        for lang, jp, at, cut in (("en", "A, bcd", 3, 1750), ("ja", "！あいう", 1, 2000),
                                  ("ja", "あいう！", 3, 3250), ("ja", "あ漢字", 1, 2000)):
            with self.subTest(jp=jp):
                doc, ed = self.make(jp, start=1000, end=4000, lang=lang)
                ed.split("g", jp_at=at, translations="copy")
                self.assertEqual(doc.members["jp"].end, cut)

    def test_beat_offset_ignores_tags_and_hard_line_break(self):
        doc, ed = self.make(start=1000, end=4000)
        doc.members["jp"].runs = [Run("あ", ins="i_a", b=1), Run(r"{\i1}", "tag", ins="i_tag", b=5),
                                  Run(r"\N", "sep"), Run("漢字", ins="i_b", b=2)]
        gid = ed.split("g", jp_at=3, translations="copy")
        self.assertEqual(doc.members["jp"].end, 2000)
        self.assertEqual(lane(doc, gid, "original")[0].text, "漢字")

    def test_copy_remaps_pinyin_format_and_comment_and_roundtrips(self):
        doc, ed = self.e07()
        anchor = [{"src": "t1", "e": 0, "a": 0, "b": 1}]
        annotation = Annotation("p", "pinyin", "cn0", anchor, "在", "zài", status="manual")
        doc.annotations[annotation.id] = annotation
        doc.members["cn0"].format = [{"anchor": anchor, "props": {"b": 1}}]
        doc.members["cn0"].extra["custom"] = {"values": [1]}
        comment = Comment("c", "g", "note", position={"before": "cn0"}, text="保存译文读音")
        doc.comments[comment.id] = comment
        doc.group("g").comments.append(comment.id)
        before = snapshot(doc)
        gid = ed.split("g", jp_at=4, translations="copy")
        copied = lane(doc, "g", "translation")[0]
        pinyin = next(a for a in doc.annotations.values() if a.member == copied.id)
        copied_anchor = [{"ins": copied.runs[0].ins, "a": 0, "b": 1}]
        self.assertEqual((pinyin.kind, pinyin.anchor, pinyin.text), ("pinyin", copied_anchor, "zài"))
        self.assertEqual(copied.format, [{"anchor": copied_anchor, "props": {"b": 1}}])
        self.assertEqual(copied.extra["custom"], {"values": [1]})
        self.assertIsNot(copied.extra["custom"], doc.members["cn0"].extra["custom"])
        self.assertEqual(doc.comments["c"].position, {"before": copied.id})
        self.assertEqual(doc.annotations["p"].member, lane(doc, gid, "translation")[0].id)
        self.assertTrue(validate(doc, ed.sources).ok)
        after = snapshot(doc)
        self.assertEqual([tx.label for tx in ed.history.done], ["拆分"])
        ed.history.undo()
        self.assertEqual(snapshot(doc), before)
        ed.history.redo()
        self.assertEqual(snapshot(doc), after)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "document.json"
            save_document(doc, path)
            self.assertEqual(snapshot(load_document(path)), after)

    def test_copy_and_legacy_distribution_cannot_be_combined(self):
        doc, ed = self.make()
        self.assert_refused(doc, ed, "无效的译文拆分方式", jp_at=3, cn_member_index=1, translations="copy")
