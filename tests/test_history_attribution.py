"""Attribution of saved backfills, including effective readers and append-only replay."""

from hashlib import sha256
import json
import shutil
import unittest

from subkit.core.history_backfill import load_attribution, load_backfill_changesets, plan_backfill, write_backfill
from subkit.core.ops import Editor
from subkit.core.text_history import NEW, history_writer
from subkit.core.workspace import DOCUMENT_FILE
from subkit.model.document import Group, Member, Run
from subkit.model.serialize import load_document, save_document
from tests import test_history_backfill as fixtures


class AttributionTests(unittest.TestCase):
    setUp = fixtures.BackfillTests.setUp
    backup = fixtures.BackfillTests.backup
    write_changeset = fixtures.BackfillTests.write_changeset
    raw_records = fixtures.BackfillTests.raw_records
    invoke = fixtures.BackfillTests.invoke

    def manifest(self, *intervals, name="归属.json", **defaults):
        path = self.project.root / name
        payload = {"format": "duosub-attribution", "version": 1, "tool": "fix_terms.py", "author": "校对者",
                   **defaults, "intervals": intervals}
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def plan(self, *manifests):
        return plan_backfill(self.episode, load_backfill_changesets([self.changesets]),
                             [load_attribution(manifest) for manifest in manifests])

    def attributed(self):
        return [r for r in self.raw_records() if r.get("type") == "attribution"]

    def test_repeatable_cli_matches_both_backup_forms_and_keeps_changesets(self):
        first = self.manifest(
            {"backup": "手调前", "batch": "整理", "reason": "批次理由", "lines": [
                {"episode": "E01", "group": "pair", "lane": "translation", "after": "手调稿", "reason": "本行理由"},
                {"episode": "E01", "group": "pair", "lane": "original"},
            ]},
            {"backup": self.oldest.name, "batch": "不覆盖", "scope": "interval"},
            {"backup": "缺失", "batch": "空", "scope": "interval"},
        )
        second = self.manifest(
            {"backup": self.after_manual.name, "batch": "补齐", "scope": "interval", "reason": "补日文", "lines": 17},
            {"backup": "（最早的备份之前）", "batch": "旧稿", "scope": "interval", "by": "unknown"},
            name="另一份.json",
        )
        args = (*self.locations, "--attribution", str(first), "--attribution", str(second))
        original = self.document.read_bytes()
        out, err = self.invoke(*args)
        self.assertEqual(err, "")
        self.assertFalse(self.history.exists())
        self.assertTrue(out.endswith(
            "  归属：3 条（按批次归属 2，对上清单 1）；点名但这一段没改 1；已对上变更单不覆盖 1\n"
            "    点名但这一段没改：S01E01 · pair · original\n"
            "合计：对上 1，对不上 2，来源不详（最早的备份之前） 1\n"
            "归属合计：3 条；点名但这一段没改 1；已对上变更单不覆盖 1\n"
            "清单里的备份「缺失」在工程里找不到\n"
        ), out)
        out, err = self.invoke(*args, "--write")
        self.assertEqual(err, "")
        self.assertTrue(out.endswith("已写入 4 条回填记录\n已写入 3 条归属记录\n"), out)
        records = self.raw_records()
        attrs = self.attributed()
        batches = {record["id"]: record for record in records if record.get("type") == "batch"}
        texts = {record["id"]: record for record in records if record.get("type") == "text"}
        self.assertEqual([(texts[a["target"]]["backup"], batches[a["batch"]]["label"], a["evidence"], a["reason"])
                          for a in attrs], [(self.after_tool.name, "整理", "list_text", "本行理由"),
                                            ("", "旧稿", "batch", None),
                                            (self.after_manual.name, "补齐", "batch", "补日文")])
        self.assertTrue(all(texts[a["target"]]["by"] == "unknown" for a in attrs))
        self.assertTrue(all(a["member"] == texts[a["target"]]["member"] for a in attrs))
        self.assertEqual([r["attribution"] for r in records if r.get("type") == "backfill"],
                         [{"file": path.name, "sha256": sha256(path.read_bytes()).hexdigest()}
                          for path in (first, second)])
        self.assertEqual(attrs[0]["manifest"], {"file": first.name, "sha256": sha256(first.read_bytes()).hexdigest()})
        self.assertEqual(self.document.read_bytes(), original)
        raw = self.history.read_bytes()
        self.assertNotIn(b"\r", raw)
        for mode in ((), ("--write",)):
            out, err = self.invoke(*args, "--json", *mode)
            report = json.loads(out)
            self.assertEqual(err, "")
            self.assertEqual(report["unknown_backups"], ["缺失"])
            self.assertEqual(report["written_attributions"], 0)
            self.assertEqual(report["episodes"][0]["created"], 0)
            self.assertEqual(report["episodes"][0]["attribution"],
                             dict(attributed=0, by_batch=0, by_list=0, unchanged_lines=1,
                                  kept_changeset=1, reattributed=0))
            self.assertEqual(report["total"], dict(matched=0, unmatched=0, before_oldest=0, created=0))
            if mode:
                self.assertEqual(report["written"], 0)
            self.assertEqual(self.history.read_bytes(), raw)

    def test_effective_readers_and_reattribution_of_an_existing_record(self):
        self.invoke(*self.locations, "--write")
        original = self.history.read_bytes()
        first = self.manifest({"backup": "手调前", "batch": "新批次", "scope": "interval", "reason": "归属理由"})
        out, _ = self.invoke(*self.locations, "--attribution", str(first), "--write", "--json")
        report = json.loads(out)
        self.assertEqual((report["written"], report["written_attributions"]), (0, 1))
        self.assertEqual(report["episodes"][0]["attribution"],
                         dict(attributed=1, by_batch=1, by_list=0, unchanged_lines=0, kept_changeset=0, reattributed=0))
        self.assertTrue(self.history.read_bytes().startswith(original))
        self.episode.reset_text_history()
        history = self.episode.text_history
        doc = self.episode.document
        member = doc.members["cn"]
        attr, = self.attributed()
        batch = next(r for r in history.batches() if r["id"] == attr["batch"])
        self.assertEqual(batch["label"], "新批次")
        self.assertEqual(batch["at"], fixtures._local(2024, 1, 2, 12, 0, 34).isoformat())
        self.assertTrue(batch["attributed"] and batch["backfilled"])
        self.assertEqual(history.batch_of(member), batch["id"])
        self.assertEqual(history.text_before_batch(member, batch["id"]), "统一稿")
        self.assertEqual(history.changed_since(member, batch["id"]), "changed")
        self.assertEqual((history.state(member), history.mark_state(member)), ("tool", "tool"))
        self.assertEqual(history.record(attr["target"])["by"], "unknown")
        effective = history.explaining_record(member)
        self.assertEqual((effective["id"], effective["reason"], history_writer(effective)),
                         (attr["target"], "归属理由", "工具：fix_terms.py · 按批次归属（整段）"))
        entry = history.version_list(member, doc, self.episode.sources)[-1]
        self.assertEqual((entry.record_id, entry.batch_label, entry.reason, entry.writer),
                         (attr["target"], "新批次", "归属理由", "工具：fix_terms.py · 按批次归属（整段）"))
        out, _ = self.invoke("--episode", "E01", "--row", "1", command=("history",))
        self.assertIn("工具：fix_terms.py · 按批次归属（整段）（回填） · 新批次 · 归属理由", out)

        second = self.manifest({"backup": self.after_tool.name, "batch": "待确认", "by": "unknown", "lines": [
            {"episode": "S01E01", "member": "cn", "after": "手调稿"},
        ]}, name="待确认.json")
        plan = self.plan(second)
        self.assertEqual(plan.attribution.reattributed, 1)
        self.assertEqual(write_backfill(self.episode, plan), 0)
        self.assertEqual(plan.written_attributions, 1)
        self.assertEqual(history.mark_state(member), "unknown")
        self.assertEqual(history_writer(history.explaining_record(member)), "来源不详")
        self.assertEqual(history.version_list(member, doc, self.episode.sources)[-1].batch_label, "待确认")
        self.assertEqual(len(self.attributed()), 2)
        raw = self.history.read_bytes()
        self.assertEqual(write_backfill(self.episode, plan), 0)
        self.assertEqual(plan.written_attributions, 0)
        self.assertEqual(self.plan(first, second).attribution.attributed, 0)
        self.assertEqual(self.history.read_bytes(), raw)

    def add_member(self, doc, mid, text, *, group=None, lane="translation", index=None):
        gid = group or mid
        doc.members[mid] = Member(mid, gid, "zh-Hans", lane, "dialogue", 1000, 3000, style="CN",
                                  runs=[Run(text, ins=mid)])
        row = Group(gid, members=[mid])
        if index is None:
            doc.groups.append(row)
        else:
            doc.groups.insert(index, row)
        doc.structure_changed()

    def test_listed_neighbours_use_next_snapshot_and_skip_other_lanes(self):
        snapshot = load_document(self.after_manual)
        self.add_member(snapshot, "prev", "上一句", index=0)
        self.add_member(snapshot, "other-lane", "别轨", lane="original", index=1)
        self.add_member(snapshot, "next", "下一句")
        self.add_member(snapshot, "far", "远句")
        save_document(snapshot, self.after_manual)
        file = self.manifest({"backup": "手调前", "episodes": ["E01"], "batch": "挪行", "reason": "批次理由", "lines": [
            {"episode": "E01", "member": "cn", "neighbours": True, "after": "手调稿"},
            {"episode": "E01", "member": "next", "reason": "点名优先"},
        ]})
        plan = self.plan(file)
        self.assertEqual((plan.intervals[1].created, plan.attribution.by_list, plan.attribution.by_batch), (4, 1, 2))
        self.assertEqual(write_backfill(self.episode, plan), 8)
        attrs = {a["member"]: (a["evidence"], a["reason"]) for a in self.attributed()}
        self.assertEqual(attrs, {"cn": ("list_text", "批次理由"), "prev": ("batch", "批次理由"),
                                 "next": ("batch", "点名优先")})
        self.assertEqual(self.plan(file).attribution.attributed, 0)

    def test_new_lines_add_counts_without_changing_previous_categories(self):
        oldest = load_document(self.oldest)
        self.add_member(oldest, "old-new", "早期新增")
        save_document(oldest, self.oldest)
        doc = self.episode.document
        self.add_member(doc, "new-final", "末段新增")
        self.add_member(doc, "blank", "")
        self.episode.save()
        file = self.manifest({"backup": "另存稿", "batch": "补行", "scope": "interval"})
        args = (*self.locations, "--attribution", str(file))
        out, _ = self.invoke(*args, "--write")
        self.assertIn("「另存稿」之后：对上 0，对不上 1，新建的行 1", out)
        self.assertIn("合计：对上 1，对不上 2，来源不详（最早的备份之前） 2，新建的行 1", out)
        text = {r["member"]: r for r in self.raw_records() if r.get("type") == "text"}
        self.assertNotIn("blank", text)
        self.assertEqual((text["old-new"]["before"], text["old-new"]["op"]), (None, "最早的备份之前，新增，来源不详"))
        self.assertEqual((text["new-final"]["before"], text["new-final"]["op"], text["new-final"]["from"]),
                         (None, "在「另存稿」这一批前后新增，来源不详", []))
        self.episode.reset_text_history()
        history = self.episode.text_history
        batch = history.batch_of(doc.members["new-final"])
        self.assertIs(history.text_before_batch(doc.members["new-final"], batch), NEW)
        self.assertEqual(history.changed_since(doc.members["new-final"], batch), "new")
        self.assertFalse(self.plan(file).has_records)

    def test_excluded_episodes_and_live_writers_are_never_attributed(self):
        other = self.project.add_episode("S01E02", number=2)
        other.sources = self.episode.sources
        shutil.copytree(self.episode.dir / "sources", other.dir / "sources", dirs_exist_ok=True)
        other.document = load_document(self.document)
        other.document.episode = other.id
        other.save()
        directory = other.dir / "journal" / "backups"
        directory.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.after_manual, directory / self.after_manual.name)
        history = self.episode.text_history
        editor = Editor(self.episode.document, self.episode.sources)
        history.attach(editor)
        self.addCleanup(history.detach)
        with editor.writing(by="manual", tool="DuoSub"):
            editor.replace_text("ja", "保留手改")
        self.episode.save()
        file = self.manifest({"backup": self.after_manual.name, "batch": "只认第一集", "episodes": ["E01"],
                              "scope": "interval"})
        out, _ = self.invoke("--attribution", str(file), "--write", "--json")
        report = json.loads(out)
        self.assertEqual(report["unknown_backups"], [])
        self.assertEqual([ep["attribution"]["attributed"] for ep in report["episodes"]], [1, 0])
        self.assertEqual(self.attributed()[0]["member"], "ja")
        self.assertNotIn(self.attributed()[0]["target"], {r["id"] for r in self.raw_records()
                                                         if r.get("by") == "manual"})
        self.assertEqual(load_document(self.episode.dir / DOCUMENT_FILE).members["ja"].extra["text_src"]["by"], "manual")

    def test_batch_reuse_and_oldest_interval_precede_same_time_edit(self):
        oldest = load_document(self.oldest)
        self.add_member(oldest, "early", "旧字")
        save_document(oldest, self.oldest)
        later = load_document(self.after_tool)
        self.add_member(later, "early", "新字")
        save_document(later, self.after_tool)
        # Emulate a history created before oldest NEW lines were backfilled.
        changesets = load_backfill_changesets([self.changesets])
        old_plan = plan_backfill(self.episode, changesets)
        old_plan.before_oldest = [record for record in old_plan.before_oldest if record["member"] != "early"]
        self.assertEqual(write_backfill(self.episode, old_plan), 5)
        file = self.manifest(
            {"backup": self.oldest.name, "batch": "同批", "scope": "interval"},
            {"backup": self.after_tool.name, "batch": "同批", "scope": "interval"},
        )
        plan = self.plan(file)
        stale = self.plan(file)
        self.assertEqual(write_backfill(self.episode, plan), 1)
        self.assertEqual(plan.written_attributions, 2)
        self.assertEqual(write_backfill(self.episode, stale), 0)
        self.assertEqual(stale.written_attributions, 0)
        history = self.episode.text_history
        attrs = self.attributed()
        self.assertEqual(attrs[0]["batch"], attrs[1]["batch"])
        self.assertEqual(len([batch for batch in history.batches() if batch.get("attributed")]), 1)
        self.assertEqual([record["after"] for record in history.versions("early")], ["旧字", "新字"])
        self.assertEqual(history.text_before_batch(later.members["early"], attrs[0]["batch"]), "旧字")

    def test_refuses_whole_file_before_any_append(self):
        valid = {"backup": "手调前", "batch": "整理", "scope": "interval"}
        for value in ("manual", "restore", "other"):
            with self.subTest(by=value):
                file = self.manifest(valid, {**valid, "by": value})
                out, err = self.invoke("--attribution", str(file), "--write", code=2)
                self.assertEqual(out, "")
                self.assertTrue(err.endswith(f": error: 归属清单不能写 by={value}\n"), err)
                self.assertFalse(self.history.exists())
        for args in ({"format": "other"}, {"version": True}, {"version": 2}):
            with self.subTest(**args):
                file = self.manifest(valid, **args)
                out, err = self.invoke("--attribution", str(file), "--write", code=2)
                self.assertEqual(out, "")
                self.assertTrue(err.endswith(f": error: 无法识别的归属清单：{file}\n"), err)
                self.assertFalse(self.history.exists())
