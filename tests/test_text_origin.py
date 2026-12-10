"""Lines whose text is no longer the source subtitle's (docs/TEXT-HISTORY.md §3.1; acceptance A1, A3–A7)."""
from __future__ import annotations

import json
import unittest

from tests import test_stage0 as stage0
from subkit.core.changeset import apply_changes, load_changeset
from subkit.core.editor_text import editing_text
from subkit.core.ops import Editor
from subkit.core.text_origin import CHANGED, DELETED, HIDDEN, KEPT, NEW, SAME, TextOrigins, judge, normalized
from subkit.model.document import Document, Group, Member, Run
from subkit.model.source import Source, SourceEvent


def single(text: str, *, kind: str = "dialogue"):
    src = Source("t", "zh-Hant", "translation", "ass", "unused", "unused", "hash", 9, "utf-8", "lf",
                 events=[SourceEvent(0, "Dialogue", 100, 1000, text)])
    doc = Document("E1")
    doc.members["m"] = Member("m", "g", "zh-Hant", "translation", "dialogue", 100, 1000,
                              runs=[Run(text, src="t", e=0, b=len(text))])
    doc.groups.append(Group("g", kind=kind, members=["m"]))
    doc.structure_changed()
    return doc, {"t": src}


class Normalisation(unittest.TestCase):
    def test_comparison_form(self):
        self.assertEqual(normalized("{\\fad(100,0)}拿來\\N當對手  倒還夠格 "), "拿來 當對手 倒還夠格")
        self.assertEqual(normalized("嗨～！"), normalized("嗨~!"))
        self.assertNotEqual(normalized("拿來當對手"), normalized("拿來當對手!"))


class SingleLine(unittest.TestCase):
    def setUp(self):
        self.doc, self.sources = single("不行 萬萬不可")
        self.editor = Editor(self.doc, self.sources)
        self.origins = TextOrigins(self.doc, self.sources)

    def status(self):
        self.origins.refresh()
        return self.origins.get("m").status

    def test_untouched_line_is_the_source(self):
        origin = self.origins.get("m")
        self.assertEqual((origin.status, origin.original, origin.basis), (SAME, "不行 萬萬不可", "source"))
        self.assertIsNone(self.origins.status("m"))
        self.assertEqual(self.origins.counts(), {("translation", SAME): 1})

    def test_rewording_is_changed_and_keeps_the_original(self):
        self.editor.replace_text("m", "不行 絕對不可以")
        self.assertEqual(self.status(), CHANGED)
        self.assertEqual(self.origins.get("m").original, "不行 萬萬不可")

    def test_deleting_and_retyping_the_same_character_is_not_changed(self):
        self.editor.delete_range("m", 0, 1)
        self.assertEqual(self.status(), CHANGED)
        self.editor.insert_text("m", 0, "不")
        self.assertEqual(self.editor.visible_text("m"), "不行 萬萬不可")
        self.assertEqual(self.status(), SAME)

    def test_one_space_added_or_removed_is_changed(self):
        self.editor.replace_text("m", "不行 萬萬 不可")
        self.assertEqual(self.status(), CHANGED)
        self.editor.history.undo()
        self.assertEqual(self.status(), SAME)
        self.editor.replace_text("m", "不行萬萬不可")
        self.assertEqual(self.status(), CHANGED)

    def test_hiding_an_edge_piece_is_changed(self):
        self.assertIsNotNone(self.editor.hide_range("m", 0, 3))
        self.assertEqual(self.status(), CHANGED)
        self.assertEqual(self.origins.get("m").original, "不行 萬萬不可")

    def test_whole_line_rewritten_still_has_its_original(self):
        self.editor.replace_text("m", "沒門")
        origin = judge(self.doc.members["m"], self.sources, self.doc.tombstones)
        self.assertEqual((origin.status, origin.original), (CHANGED, "不行 萬萬不可"))

    def test_display_pieces_show_what_was_deleted_hidden_and_typed(self):
        self.assertEqual(self.origins.pieces("m"), ([("不行 萬萬不可", KEPT)], [("不行 萬萬不可", False)]))
        self.editor.replace_text("m", "不行 絕對不可以")
        self.origins.refresh()
        original, current = self.origins.pieces("m")
        self.assertEqual("".join(t for t, _how in original), "不行 萬萬不可")
        self.assertEqual("".join(t for t, how in original if how == DELETED), "萬萬")
        self.assertEqual("".join(t for t, _typed in current), "不行 絕對不可以")
        self.assertEqual("".join(t for t, typed in current if typed), "絕對以")
        self.editor.history.undo()
        self.editor.hide_range("m", 0, 3)
        self.origins.refresh()
        original, current = self.origins.pieces("m")
        self.assertTrue("".join(t for t, how in original if how == HIDDEN).startswith("不行"))
        self.assertEqual("".join(t for t, _typed in current), self.editor.visible_text("m"))

    def test_songs_info_and_comment_members_are_not_tracked(self):
        for kind in ("song", "info"):
            doc, sources = single("啦啦啦", kind=kind)
            Editor(doc, sources).replace_text("m", "嘿嘿")
            self.assertIsNone(TextOrigins(doc, sources).get("m"))
        self.doc.members["m"].role = "comment"
        self.origins.refresh()
        self.assertIsNone(self.origins.get("m"))

    def test_refresh_of_given_members_reports_what_changed(self):
        self.editor.replace_text("m", "沒門")
        self.assertEqual(self.origins.refresh(["m"]), {"m"})
        self.assertEqual(self.origins.refresh(["m"]), set())
        self.editor.history.undo()
        self.assertEqual(self.origins.refresh(["m"]), {"m"})
        self.assertEqual(self.origins.get("m").status, SAME)


class MergedEpisode(unittest.TestCase):
    setUp = stage0.Stage0.setUp
    tearDown = stage0.Stage0.tearDown
    merged = stage0.Stage0.merged

    def changed(self, origins):
        origins.refresh()
        return {mid for mid in self.doc.members if origins.status(mid) == CHANGED}

    def member(self, text):
        return next(m for m in self.doc.members.values() if editing_text(m) == text)

    def test_a1_fresh_merge_marks_nothing(self):
        for mode in ("keep", "compact"):
            doc = self.merged(mode)
            origins = TextOrigins(doc, self.sources)
            counts = origins.counts()
            self.assertEqual({status for _lane, status in counts}, {SAME}, (mode, counts))
            self.assertEqual({lane for lane, _status in counts}, {"translation", "original"})
            self.assertTrue(any(doc.group(m.group).kind == "sign" and origins.get(m.id) for m in doc.members.values()))

    def test_a3_changeset_marks_exactly_its_lines(self):
        self.doc = self.merged()
        targets = [self.member("你好啊"), self.member("再见")]
        changes = [{"id": n, "episode": "E1", "group": m.group, "member": m.id,
                    "expect": {"text": editing_text(m)}, "set": {"text": new}, "reason": "测试"}
                   for n, (m, new) in enumerate(zip(targets, ["你好", "回头见"]), 1)]
        path = self.tmp / "changes.json"
        path.write_text(json.dumps({"format": "duosub-changeset", "format_version": 1, "label": "测试",
                                    "changes": changes}, ensure_ascii=False), encoding="utf-8")
        origins = TextOrigins(self.doc, self.sources)
        apply_changes(Editor(self.doc, self.sources), load_changeset(path).changes, label="测试")
        self.assertEqual(self.changed(origins), {m.id for m in targets})

    def test_a5_split_merge_move_and_copy_keep_the_wording(self):
        self.doc = self.merged()
        editor = Editor(self.doc, self.sources)
        origins = TextOrigins(self.doc, self.sources)
        jp = self.member("あっ 今日は いい天気だね")
        gid = jp.group
        tail = editor.split(gid, jp_at=editing_text(jp).index("今日"), translations="copy")
        self.assertIsNotNone(tail)
        self.assertEqual(self.changed(origins), set())
        copies = [m for m in self.doc.members.values() if origins.get(m.id) and origins.get(m.id).basis == "copy"]
        self.assertEqual(len(copies), 1)
        self.assertEqual(origins.get(copies[0].id).status, SAME)
        editor.merge_with_next(gid)
        self.assertEqual(self.changed(origins), set())
        self.assertTrue(editor.move_phrase(gid, "original", "tail_to_next"))
        self.assertEqual(self.changed(origins), set())
        whole = self.member("こんにちは").group
        new_groups = editor.duplicate_groups([whole])
        self.assertEqual(len(new_groups), 1)
        self.assertEqual(self.changed(origins), set())
        copied = [origins.get(mid) for mid in self.doc.group(new_groups[0]).members]
        self.assertEqual([(o.basis, o.status) for o in copied], [("copy", SAME)] * 2)

    def test_a5_a_copy_is_compared_with_its_whole_source_line(self):
        self.doc = self.merged()
        editor = Editor(self.doc, self.sources)
        jp = self.member("あっ 今日は いい天気だね")
        editor.split(jp.group, jp_at=editing_text(jp).index("今日"), cn_member_index=1)
        head = self.member("あっ")
        copy_gid = editor.duplicate_groups([head.group])[0]
        copy = next(m for m in self.doc.members_of(self.doc.group(copy_gid)) if m.lane == "original")
        origin = TextOrigins(self.doc, self.sources).get(copy.id)
        self.assertEqual((origin.basis, origin.status, origin.original),
                         ("copy", CHANGED, "あっ 今日は いい天気だね"))

    def test_a5_trimming_a_copied_translation_after_a_split_is_changed(self):
        self.doc = self.merged()
        editor = Editor(self.doc, self.sources)
        jp = self.member("あっ 今日は いい天気だね")
        tail = editor.split(jp.group, jp_at=editing_text(jp).index("今日"), translations="copy")
        cn = next(m for m in self.doc.members_of(self.doc.group(tail)) if m.lane == "translation")
        editor.replace_text(cn.id, editing_text(cn)[:2])
        self.assertEqual(self.changed(TextOrigins(self.doc, self.sources)), {cn.id})

    def test_a6_hidden_piece_marks_but_automatic_filler_does_not(self):
        self.doc = self.merged()
        jp = self.member("あっ 今日は いい天気だね")
        self.assertIsNotNone(Editor(self.doc, self.sources).hide_range(jp.id, 0, 3))
        self.assertEqual(self.changed(TextOrigins(self.doc, self.sources)), {jp.id})
        self.doc = self.merged("compact")
        self.assertTrue(any(c.kind == "hidden_filler" for c in self.doc.comments.values()))
        self.assertEqual(self.changed(TextOrigins(self.doc, self.sources)), set())

    def test_step_refresh_matches_a_full_judgement_on_do_undo_and_redo(self):
        self.doc = self.merged()
        editor = Editor(self.doc, self.sources)
        origins = TextOrigins(self.doc, self.sources)
        reported = []
        editor.history.listeners.append(lambda tx, _how: reported.append(origins.apply_step(tx)))
        jp, cn = self.member("あっ 今日は いい天気だね").id, self.member("你好啊").id

        def check(where):
            full = TextOrigins(self.doc, self.sources)
            self.assertEqual({mid: origins.get(mid) for mid in self.doc.members},
                             {mid: full.get(mid) for mid in self.doc.members}, where)

        def jp_text():
            return editing_text(self.doc.members[jp])

        steps = [
            ("replace", lambda: editor.replace_text(cn, "你好")),
            ("hide", lambda: editor.hide_range(jp, 0, 3)),
            ("delete", lambda: editor.delete_range(jp, 0, 1)),
            ("split", lambda: editor.split(self.doc.members[jp].group, jp_at=jp_text().index("いい"),
                                           translations="copy")),
            ("song", lambda: editor.convert_to_song([self.doc.members[cn].group], "IN")),
        ]
        for name, step in steps:
            step()
            check("do " + name)
        self.assertTrue(any(reported))
        for name, _step in reversed(steps):
            editor.history.undo()
            check("undo " + name)
        self.assertEqual(self.changed(origins), set())
        for name, _step in steps:
            editor.history.redo()
            check("redo " + name)

    def test_a7_added_translation_is_new_not_changed(self):
        self.doc = self.merged()
        group = next(g for g in self.doc.groups if g.kind == "dialogue"
                     and not any(m.lane == "translation" for m in self.doc.members_of(g)))
        origins = TextOrigins(self.doc, self.sources)
        added = Editor(self.doc, self.sources).add_missing_language({group.id: "你在听吗"}, "translation")
        self.assertEqual(len(added), 1)
        origins.refresh()
        new = [mid for mid in self.doc.members if origins.status(mid) == NEW]
        self.assertEqual(len(new), 1)
        self.assertEqual(origins.group_status(group.id), NEW)
        self.assertEqual(self.changed(origins), set())


if __name__ == "__main__":
    unittest.main()
