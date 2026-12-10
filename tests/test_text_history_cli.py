"""CLI text history against saved, disposable bilingual projects."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from subkit import duosub_cli
from subkit.core import instance
from subkit.core.delivery import MANIFEST_NAME
from subkit.core.history_backfill import BackfillChangesets, plan_backfill, write_backfill
from subkit.core.text_history import text_hash
from subkit.core.text_origin import TextOrigins
from subkit.core.workspace import DOCUMENT_FILE, EPISODE_FILE, Episode, Project
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import load_document
from tests.test_duosub_cli import _cli


def version(number, text, writer, **fields):
    return dict(number=number, text=text, writer=writer, record_id=None, backfilled=False, evidence=None,
                batch=None, reason=None, at=None, span=None, note=None, undone=False) | fields


class TextHistoryCLITests(unittest.TestCase):
    header = {"format": "duosub-history", "format_version": 1, "episode": "S01E01"}

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.project = Project.create(self.folder / "backfill", "文字历史", translation="zh-Hans")
        self.episode = self.project.add_episode("S01E01")
        self.history_file = self.episode.dir / "history.jsonl"
        self.document_file = self.episode.dir / DOCUMENT_FILE
        self.episode_file = self.episode.dir / EPISODE_FILE
        self.changeset = self.folder / "变更.json"
        members = []
        for mid, lane, lang, style, text in (
            ("m_cn", "translation", "zh-Hans", "CN", "原句"),
            ("m_ja", "original", "ja", "JP", "元の台詞"),
        ):
            path = self.folder / f"{lang}.srt"
            path.write_text(f"1\n00:00:01,000 --> 00:00:03,000\n{text}\n\n", encoding="utf-8")
            source = self.episode.add_source(path, lang=lang, lane=lane)
            members.append(Member(mid, "pair", lang, lane, "dialogue", 1000, 3000, style=style,
                                  runs=[Run(text, src=source.id, e=0, b=len(text))]))
        self.episode.document = Document(
            self.episode.id, groups=[Group("pair", members=[member.id for member in members])],
            members={member.id: member for member in members},
        )
        self.episode.save()
        self.location = ("--episode", "1", "--row", "1")

    def invoke(self, command, *args, code=0):
        out, err = StringIO(), StringIO()
        with patch.object(instance, "duosub_running", return_value=False), redirect_stdout(out), redirect_stderr(err):
            try:
                result = duosub_cli.main([command, str(self.project.root), *args])
            except SystemExit as exc:
                result = exc.code
        self.assertEqual(result, code, out.getvalue() + err.getvalue())
        return out.getvalue(), err.getvalue()

    def write_changeset(self, before="原句", after="新版", *, dependent=False):
        change = dict(id="cn", episode=1, group="pair", member="m_cn",
                      expect={"text": before}, set={"text": after})
        changes = [change]
        if dependent:
            changes.append(dict(change, id="ja", member="m_ja", requires=["cn"],
                                expect={"text": "元の台詞"}, set={"text": "修正済み"}))
        payload = dict(format="duosub-changeset", format_version=1, label="批次尚未启用", changes=changes)
        self.changeset.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def entries(self):
        raw = self.history_file.read_bytes()
        self.assertTrue(raw.endswith(b"\n"))
        self.assertNotIn(b"\r", raw)
        return [json.loads(line) for line in raw.decode("utf-8").splitlines()]

    def write_history_fixture(self, *records):
        raw = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in (self.header, *records))
        self.history_file.write_bytes(raw.encode("utf-8"))

    def text_records(self):
        return [record for record in self.entries() if record.get("type") == "text"]

    def assert_record(self, record, member, before, after, *, by="tool", tool="改动集", batch=None):
        self.assertEqual(
            {key: record[key] for key in ("type", "episode", "group", "member", "by", "tool", "before", "after")},
            {"type": "text", "episode": "S01E01", "group": "pair", "member": member,
             "by": by, "tool": tool, "before": before, "after": after},
        )
        self.assertEqual(record.get("batch"), batch)
        self.assertRegex(record["id"], r"^h_[0-9a-f]{20}$")
        saved_member = load_document(self.document_file).members[member]
        self.assertEqual(saved_member.text, after)
        self.assertEqual(saved_member.extra["text_src"], {"by": by, "v": record["id"]})

    def test_apply_write_records_and_stamps_exact_text(self):
        self.write_changeset()
        self.invoke("apply", str(self.changeset), "--write")
        header, baseline, batch, record = self.entries()
        self.assertEqual((batch["type"], batch["label"]), ("batch", "批次尚未启用"))
        self.assertEqual(header, self.header)
        self.assertEqual(baseline["type"], "baseline")
        self.assertEqual(baseline["members"], {"m_cn": text_hash("原句"), "m_ja": text_hash("元の台詞")})
        self.assert_record(record, "m_cn", "原句", "新版", batch=batch["id"])
        out, err = self.invoke("history", *self.location, "--member", "m_cn")
        self.assertEqual(err, "")
        self.assertEqual(out.splitlines()[1], "    第 0 版 · 原字幕 · 原句")

    def test_apply_write_records_from_prepared_dependency_waves(self):
        self.write_changeset(dependent=True)
        self.invoke("apply", str(self.changeset), "--write")
        cn, ja = self.text_records()
        self.assertEqual(cn["tx"], ja["tx"])
        batch = self.entries()[2]
        self.assertEqual((batch["type"], batch["label"]), ("batch", "批次尚未启用"))
        self.assert_record(cn, "m_cn", "原句", "新版", batch=batch["id"])
        self.assert_record(ja, "m_ja", "元の台詞", "修正済み", batch=batch["id"])

    def assert_apply_rolls_back_after_history_flush(self, original_history):
        original = {path: path.read_bytes() for path in (self.document_file, self.episode_file)}

        def fail_document_save(doc, path):
            self.assertEqual(path, self.document_file)
            self.assertNotEqual(self.history_file.read_bytes(), original_history)
            record = next(record for record in reversed(self.text_records()) if record["member"] == "m_cn")
            self.assertEqual(doc.members["m_cn"].extra["text_src"], {"by": "tool", "v": record["id"]})
            self.assertEqual(record["after"], "失败版")
            raise OSError("模拟文档保存失败")

        with patch("subkit.core.workspace.save_document", side_effect=fail_document_save):
            out, err = self.invoke("apply", str(self.changeset), "--write", code=2)
        self.assertEqual(err, "")
        self.assertIn("写入失败，已撤回本次文件改动 · S01E01：模拟文档保存失败", out)
        self.assertEqual({path: path.read_bytes() for path in original}, original)
        if original_history is None:
            self.assertFalse(self.history_file.exists())
        else:
            self.assertEqual(self.history_file.read_bytes(), original_history)

    def test_failed_apply_restores_existing_history_bytes(self):
        self.write_changeset()
        self.invoke("apply", str(self.changeset), "--write")
        original = self.history_file.read_bytes()
        self.write_changeset("新版", "失败版", dependent=True)
        self.assert_apply_rolls_back_after_history_flush(original)

    def test_failed_apply_removes_new_history_file(self):
        self.write_changeset(after="失败版")
        self.assert_apply_rolls_back_after_history_flush(None)

    def test_apply_detects_history_change_after_backup(self):
        self.write_changeset()
        original_document = self.document_file.read_bytes()
        external = (json.dumps(self.header) + "\n").encode("utf-8")

        def backup_then_change(episode, label):
            backup = Episode.backup(episode, label)
            self.history_file.write_bytes(external)
            return backup

        with patch.object(duosub_cli._ApplyEpisode, "backup", backup_then_change):
            out, err = self.invoke("apply", str(self.changeset), "--write", code=2)
        self.assertEqual(err, "")
        self.assertIn("核对后集文件已变化，请重新试跑", out)
        self.assertEqual(self.document_file.read_bytes(), original_document)
        self.assertEqual(self.history_file.read_bytes(), external)

    def test_restore_write_records_writer_and_is_noop_on_repeat(self):
        backup = self.episode.backup("原稿")
        self.write_changeset()
        self.invoke("apply", str(self.changeset), "--write")
        options = ("--episode", "1", "--backup", backup.name, "--write")
        self.invoke("restore", *options)
        first, restored = self.text_records()
        self.assertEqual(first["after"], "新版")
        self.assert_record(restored, "m_cn", "新版", "原句", by="restore", tool="从备份还原")
        before = self.episode_files()
        out, err = self.invoke("restore", *options)
        self.assertEqual(err, "")
        self.assertIn("文档内容相同，未写入", out)
        self.assertEqual(self.episode_files(), before)

    def test_query_reports_stamp_and_version_count(self):
        def query():
            out, err = self.invoke("query", *self.location, "--no-export")
            self.assertEqual(err, "")
            return json.loads(out.splitlines()[0])["members"]

        self.assertEqual([(m["text_src"], m["versions"]) for m in query()], [(None, None), (None, None)])
        out, _ = self.invoke("query", *self.location, "--no-export", "--human")
        self.assertEqual([m["writer"] for m in query()], [{"state": None, "label": None}] * 2)
        self.assertEqual(out.count(" · 文字来源 无 · 写入方 无 · 无修改历史"), 2)

        self.write_changeset()
        self.invoke("apply", str(self.changeset), "--write")
        record, = self.text_records()
        # The core reader keeps the old record type in versions(); the CLI numbers text records only.
        with self.history_file.open("ab") as stream:
            observation = dict(record, type="unknown", id="h_observation")
            stream.write((json.dumps(observation, ensure_ascii=False) + "\n").encode("utf-8"))
        cn, ja = query()
        self.assertEqual((cn["text_src"], cn["versions"]), ({"by": "tool", "v": record["id"]}, 2))
        self.assertEqual((ja["text_src"], ja["versions"]), (None, 1))
        self.assertEqual(cn["writer"], {"state": "tool", "label": "工具：改动集"})
        self.assertEqual(ja["writer"], {"state": "before_history", "label": "来源不详（开始留痕之前）"})
        out, _ = self.invoke("query", *self.location, "--no-export", "--human")
        self.assertIn('时间来源 {"start":null,"end":null} · 位置来源 null'
                      ' · 文字来源 tool · 写入方 工具：改动集 · 共 2 版', out)
        self.assertIn('时间来源 {"start":null,"end":null} · 位置来源 null'
                      ' · 文字来源 无 · 写入方 来源不详（开始留痕之前） · 共 1 版', out)

    def test_history_human_and_json_exact_with_both_lanes_and_member_filter(self):
        at = "2026-12-10T03:04:59+11:00"
        batch = dict(type="batch", id="b_1", label="初校", at=at)
        cn = [
            dict(type="text", member="m_cn", at=at, id="h_1", by="manual", after="手改句"),
            dict(type="text", member="m_cn", at=at, id="h_2", by="manual", device="tablet", after="平板句"),
            dict(type="text", member="m_cn", at=at, id="h_3", by="tool", tool="改动集",
                 batch="b_1", reason="统一用词", after="工具句\n第二行"),
            dict(type="text", member="m_cn", at=at, id="h_4", by="manual", undo_of=["h_3"], after="平板句"),
            dict(type="text", member="m_cn", at=at, id="h_5", by="manual", redo_of=["h_3"], after="工具句"),
            dict(type="text", member="m_cn", at=at, id="h_6", by="restore", after="原句"),
        ]
        ja = [
            dict(type="text", member="m_ja", at=at, id="h_7", by="tool", tool="改动集",
                 author="校对员", after="修正済み"),
            dict(type="text", member="m_ja", at=at, id="h_8", by="unknown", after="元の台詞"),
        ]
        self.write_history_fixture(batch, *cn, *ja)
        result = _cli("history", "./backfill", *self.location, cwd=self.folder, module=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, (
            "  译文 zh-Hans · m_cn\n"
            "    第 0 版 · 原字幕 · 原句\n"
            "    第 1 版 · 手改 · - · - · 12-10 03:04 · 手改句\n"
            "    第 2 版 · 手改（平板） · - · - · 12-10 03:04 · 平板句\n"
            "    第 3 版 · 工具：改动集 · 初校 · 统一用词 · 12-10 03:04 · 工具句\\n第二行\n"
            "    第 4 版 · 撤销 · - · - · 12-10 03:04 · 平板句\n"
            "    第 5 版 · 重做 · - · - · 12-10 03:04 · 工具句\n"
            "    第 6 版 · 还原 · - · - · 12-10 03:04 · 原句\n"
            "  原文 ja · m_ja\n"
            "    第 0 版 · 原字幕 · 元の台詞\n"
            "    第 1 版 · 校对员 · - · - · 12-10 03:04 · 修正済み\n"
            "    第 2 版 · 来源不详 · - · - · 12-10 03:04 · 元の台詞\n"
        ))
        expected = {"episode": "S01E01", "row": 1, "members": [
            {"id": "m_cn", "lane": "translation", "records": cn, "suggestions": [], "versions": [
                version(0, "原句", "原字幕"),
                version(1, "手改句", "手改", record_id="h_1", at=at),
                version(2, "平板句", "手改（平板）", record_id="h_2", at=at),
                version(3, "工具句\n第二行", "工具：改动集", record_id="h_3", at=at, batch="初校", reason="统一用词"),
                version(4, "平板句", "撤销", record_id="h_4", at=at),
                version(5, "工具句", "重做", record_id="h_5", at=at),
                version(6, "原句", "还原", record_id="h_6", at=at),
            ]},
            {"id": "m_ja", "lane": "original", "records": ja, "suggestions": [], "versions": [
                version(0, "元の台詞", "原字幕"),
                version(1, "修正済み", "校对员", record_id="h_7", at=at),
                version(2, "元の台詞", "来源不详", record_id="h_8", at=at),
            ]},
        ]}
        out, err = self.invoke("history", *self.location, "--json")
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out), expected)
        out, err = self.invoke("history", *self.location, "--member", "m_ja", "--json")
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out), {**expected, "members": expected["members"][1:]})

    def test_history_without_file_prints_message_and_empty_record_lists(self):
        out, err = self.invoke("history", *self.location)
        self.assertEqual((out, err), ("这一集还没有修改历史\n", ""))
        out, err = self.invoke("history", *self.location, "--json")
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out), {"episode": "S01E01", "row": 1, "members": [
            {"id": "m_cn", "lane": "translation", "records": [], "suggestions": [],
             "versions": [version(0, "原句", "原字幕")]},
            {"id": "m_ja", "lane": "original", "records": [], "suggestions": [],
             "versions": [version(0, "元の台詞", "原字幕")]},
        ]})
        self.assertFalse(self.history_file.exists())

    def test_regroup_history_matches_panel_with_and_without_suggestions(self):
        from PySide6.QtWidgets import QApplication
        from subkit_app.views.source_panel import SourcePanel

        source_file = self.folder / "两句.srt"
        source_file.write_text("1\n00:00:01,000 --> 00:00:02,000\n原句\n\n"
                               "2\n00:00:02,000 --> 00:00:03,000\n下句\n\n", encoding="utf-8")
        source = self.episode.add_source(source_file, lang="zh-Hans", lane="translation")
        doc = self.episode.document
        member = doc.members["m_cn"]
        first = Run("原句", src=source.id, e=0, b=2)
        second = Run("下句", src=source.id, e=1, b=2)
        member.runs = [first, Run("　", kind="sep"), second]
        with patch("subkit.core.workspace.time.strftime", return_value="20261128-233259"):
            self.episode.backup_document(doc, "逐段分组前")
        member.runs = [Run(r"{\i1}", kind="tag"), first]
        with patch("subkit.core.workspace.time.strftime", return_value="20261128-234700"):
            self.episode.backup_document(doc, "拼接前")
        self.episode.save()
        saved = self.document_file.read_bytes()
        self.assertEqual(write_backfill(self.episode, plan_backfill(self.episode, BackfillChangesets())), 1)
        raw, = self.text_records()
        self.assertEqual(raw["before"], "原句　下句")
        self.assertEqual(raw["after"], "原句")

        history = self.episode.text_history
        app = QApplication.instance() or QApplication([])
        panel = SourcePanel()
        self.addCleanup(panel.close)
        panel.set_data(doc, self.episode.sources, TextOrigins(doc, self.episode.sources), history=history)
        span = "在「逐段分组前」和「拼接前」两个备份之间（11-28 23:32–23:47）"
        note = "没有改字：这一步改的是这一行包含哪几句原文（分组、拼接或挪行）；和原字幕相同"
        options = (*self.location, "--member", member.id)
        expected = [
            "    第 0 版 · 原字幕 · 原句",
            "    第 1 版 · 最早的备份里 · 原句　下句",
            f"    第 2 版 · 来源不详（回填） · - · - · {span} · 原句 · {note}",
        ]
        suggestion = dict(type="suggestion", id="s_1", member=member.id, target="prehistory",
                          verdict="pending", batch="复核", text="建议句")
        for suggest in (False, True):
            with self.subTest(suggest=suggest):
                lines = expected[:]
                if suggest:
                    history.add_suggestions([suggestion], doc)
                    lines.insert(2, "      待定的建议 · 复核 · 裁定：待定 · 建议句")
                panel.show_group(doc.groups[0])
                app.processEvents()
                out, err = self.invoke("history", *options)
                self.assertEqual(err, "")
                self.assertEqual(out.splitlines()[1:], lines)
                plain = panel.toPlainText()
                self.assertEqual(re.findall(r"第 (\d+) 版 ·", plain), re.findall(r"第 (\d+) 版 ·", out))
                self.assertIn("第 1 版 · 最早的备份里", plain)
                self.assertIn(span, plain)
                self.assertEqual(plain.count("11-28 23:32"), 1)
                fmt = panel.document().find(note).charFormat()
                self.assertTrue(fmt.fontItalic())
                self.assertEqual(fmt.foreground().color().name(), "#8c959f")
                self.assertEqual("待定的建议" in plain, suggest)

                out, _ = self.invoke("history", *options, "--json")
                item, = json.loads(out)["members"]
                self.assertEqual(item["records"], [raw])
                self.assertEqual(item["versions"], [
                    version(0, "原句", "原字幕"), version(1, "原句　下句", "最早的备份里"),
                    version(2, "原句", "来源不详", record_id=raw["id"], backfilled=True,
                            at=raw["at"], span=span, note=note),
                ])
        history.append_block([
            dict(type="batch", id="b_regroup", label="分组"),
            dict(type="attribution", id="a_regroup", target=raw["id"], batch="b_regroup", by="tool",
                 tool="脚本", scope="interval", evidence="batch", reason="移出下一句"),
        ])
        panel.show_group(doc.groups[0])
        self.assertIn(f"第 2 版 · 回填 · 工具：脚本 · 按批次归属（整段） · 分组 · 移出下一句 · {span}",
                      panel.toPlainText())
        self.assertEqual(self.document_file.read_bytes(), saved)

    def test_backfill_spans_use_the_record_block_and_require_times_in_names(self):
        oldest, next_day, last = (
            "document-20261128-233259-初稿.json",
            "document-20261129-000000-复校.json",
            "document-20261130-035900-终校.json",
        )
        no_time = "document-20261210-日期稿.json"
        first_block = dict(type="backfill", id="b_first", backups=[oldest, next_day, last])
        second_block = dict(type="backfill", id="b_second", backups=[oldest, no_time, "旧备份.json"])
        entries = [
            ("", None, "旧句"),
            (oldest, "旧句", "初稿"),
            (last, "初稿", "原句"),
            (no_time, "原句", "又改"),
            ("旧备份.json", "又改", "原句"),
        ]
        records = [dict(type="text", member="m_cn", id=f"h_{i}", at=f"2026-11-{25+i}T00:00:00+11:00",
                        before=before, after=after, by="unknown", backup=backup, backfilled=True)
                   for i, (backup, before, after) in enumerate(entries)]
        self.write_history_fixture(first_block, *records[:3], second_block, *records[3:])
        out, _ = self.invoke("history", *self.location, "--member", "m_cn", "--json")
        item, = json.loads(out)["members"]
        self.assertEqual(item["records"], records)
        self.assertEqual([entry["span"] for entry in item["versions"]], [
            None, "最早的备份（11-28 23:32）之前",
            "在「初稿」和「复校」两个备份之间（11-28 23:32–11-29 00:00）",
            "在「终校」这个备份之后（11-30 03:59 起）", None, None,
        ])

    def test_query_and_history_show_attribution_without_changing_records(self):
        at = "2026-11-28T23:32:59+11:00"
        record = dict(type="text", member="m_cn", at=at, id="h_1", by="unknown",
                      before="旧句", after="原句", backfilled=True, backup="archive.json")
        self.write_history_fixture(record)
        options = (*self.location, "--no-export")
        out, _ = self.invoke("query", *options)
        self.assertEqual(json.loads(out.splitlines()[0])["members"][0]["writer"],
                         {"state": "unknown", "label": "来源不详（回填）"})
        attribution = dict(type="attribution", id="attr", target=record["id"], by="tool", tool="脚本",
                           batch="b_1", scope="listed", evidence="list_text", reason="按原稿重分")
        self.write_history_fixture(record, dict(type="batch", id="b_1", label="分组"), attribution)
        saved = self.history_file.read_bytes()
        out, _ = self.invoke("query", *options)
        member = json.loads(out.splitlines()[0])["members"][0]
        self.assertIsNone(member["text_src"])
        label = "工具：脚本 · 对上清单"
        self.assertEqual(member["writer"], {"state": "tool", "label": f"{label}（回填）"})
        out, _ = self.invoke("query", *options, "--human")
        # Same count as the source panel: original, the earliest backup's 「旧句」 and the record.
        self.assertIn(f"文字来源 无 · 写入方 {label}（回填） · 共 3 版", out)
        out, _ = self.invoke("history", *self.location, "--member", "m_cn", "--json")
        item, = json.loads(out)["members"]
        self.assertEqual(item["records"], [record])
        self.assertEqual(item["versions"][-1], version(2, "原句", label, record_id="h_1", at=at,
                         backfilled=True, evidence="list_text", batch="分组", reason="按原稿重分"))
        out, _ = self.invoke("history", *self.location, "--member", "m_cn")
        self.assertIn(f"第 2 版 · {label}（回填） · 分组 · 按原稿重分 · - · 原句", out)
        self.assertEqual(self.history_file.read_bytes(), saved)

    def test_version_note_checks_stored_text_provenance(self):
        source = {"src": "cn", "text": "前句"}
        tags = [{"kind": "tag", "text": r"{\i1}"}, {"kind": "sep", "text": "　"}]
        inserted = {"ins": "i_text", "text": "改字", "render_src": "cn"}
        records = [
            dict(before="前文", after="前句", runs=[source, *tags]),
            dict(before="前句", after="改字", runs=[source, inserted]),
            dict(before="改字", after="原句", runs=None),
            dict(before=None, after="前句", runs=[source]),
            dict(before="前句", after="前句", runs=[source]),
        ]
        self.write_history_fixture(*(dict(type="text", member="m_cn", id=f"h_{i}", by="tool", **record)
                                     for i, record in enumerate(records)))
        out, _ = self.invoke("history", *self.location, "--member", "m_cn", "--json")
        item, = json.loads(out)["members"]
        self.assertEqual([entry["note"] for entry in item["versions"] if entry["record_id"]], [
            "没有改字：这一步改的是这一行包含哪几句原文（分组、拼接或挪行）", None, None, None, None,
        ])

    def test_history_reserves_backfill_first_positional_word(self):
        for options in ((), ("--json",)):
            with self.subTest(options=options):
                result = _cli("history", *options, "backfill", str(self.project.root), "--write")
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                if options:
                    self.assertEqual(json.loads(result.stdout)["written"], 0)
                else:
                    self.assertEqual(result.stdout.splitlines()[-1], "已写入 0 条回填记录")
        self.assertFalse(self.history_file.exists())

    def episode_files(self):
        root = self.episode.dir
        return {path.relative_to(root): path.read_bytes() if path.is_file() else None for path in root.rglob("*")}

    def test_read_only_paths_preserve_entire_episode_directory(self):
        backup = self.episode.backup("原稿")
        self.write_changeset(dependent=True)
        export = self.folder / "成品"
        for has_history in (False, True):
            with self.subTest(has_history=has_history):
                if has_history:
                    self.write_history_fixture(dict(type="text", member="m_cn", id="h_old",
                                                    by="tool", after="与保存文档不一致"))
                before = self.episode_files()
                self.invoke("export", "--out", str(export), "--no-embed-fonts")
                self.assertEqual(self.episode_files(), before)
                commands = (
                    ("query", *self.location),
                    ("status", "--manifest", str(export / MANIFEST_NAME)),
                    ("check", "--episode", "1", "--only", "short_duration"),
                    ("history", *self.location, "--json"),
                    ("apply", str(self.changeset)),
                    ("restore", "--episode", "1", "--backup", backup.name),
                )
                for command, *args in commands:
                    with self.subTest(command=command):
                        _, err = self.invoke(command, *args)
                        self.assertEqual(err, "")
                        self.assertEqual(self.episode_files(), before)
