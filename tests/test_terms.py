"""Terminology table validation, read-only checking, CLI, and review packets."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from subkit.core.review import build_packet
from subkit.core.terms import TERMS_PATH, Term, check_terms, load_terms, save_terms, validate_terms
from subkit.core.workspace import Project
from subkit.model.document import Annotation, Document, Group, Member, Run
from subkit.proc import CancelledError
from tests.test_duosub_cli import _cli, _project_files


def _table(entries):
    return {"format": "duosub-terms", "format_version": 1, "terms": entries}


TABLE = validate_terms(_table([
    {"ja": ["ジャニナ", "ヤニナ"], "zh": "约阿尼纳", "note": "地名"},
    {"ja": "伯爵", "zh": ["伯爵", "公爵"]},
    {"ja": "ヤニーナ", "zh": "雅尼納"},
    {"ja": "東京", "zh": "东京"},
]))


def _group(doc, gid, original, translation=None, *, kind="dialogue", hidden=False, comment=False, start=91815):
    group = Group(gid, kind=kind, flags=["hidden"] if hidden else [])
    doc.groups.append(group)
    for lane, lang, style, texts in (("original", "ja", "JP", original),
                                     ("translation", "zh-Hant", "CN", translation)):
        if texts is None:
            continue
        role = "comment" if comment and lane == "translation" else kind
        for i, text in enumerate((texts,) if isinstance(texts, str) else texts):
            mid = f"{gid}-{lane}-{i}"
            group.members.append(mid)
            doc.members[mid] = Member(mid, gid, lang, lane, role, start, start + 1500, style=style,
                                      runs=[Run(text, ins=f"ins-{mid}", b=len(text))])
    return group


def _baseline_document():
    doc = Document("S01E01")
    _group(doc, "paired", r"{\i1}ジャニナです", "約阿尼納")
    _group(doc, "unpaired", "伯爵")
    return doc


class TermFileTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / TERMS_PATH

    def test_string_list_empty_table_and_atomic_round_trip(self):
        self.assertIsNone(load_terms(self.path))
        save_terms(self.path, TABLE)
        self.assertEqual(load_terms(self.path), TABLE)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw, _table([
            {"ja": ["ジャニナ", "ヤニナ"], "zh": ["约阿尼纳"], "note": "地名"},
            {"ja": ["伯爵"], "zh": ["伯爵", "公爵"]},
            {"ja": ["ヤニーナ"], "zh": ["雅尼納"]},
            {"ja": ["東京"], "zh": ["东京"]},
        ]))
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "第 2 条的 zh"):
            save_terms(self.path, [TABLE[0], Term(("字",), (" ",))])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        save_terms(self.path, ())
        self.assertEqual(load_terms(self.path), ())

    def test_rejects_wrong_wrapper_and_version(self):
        for data, message in [
            ([], "术语表应为 JSON 对象"),
            (dict(_table([]), format="other"), "format 必须为 duosub-terms"),
            (dict(_table([]), format_version=2), "format_version 必须为整数 1"),
            (dict(_table([]), format_version=True), "format_version 必须为整数 1"),
            (dict(_table([]), format_version=1.0), "format_version 必须为整数 1"),
            (dict(_table([]), terms=None), "terms 应为列表"),
            (dict(_table([]), extra=""), "未知字段.*extra"),
        ]:
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, message):
                validate_terms(data)

    def test_rejects_invalid_entries_with_one_based_index(self):
        for entry, message in [
            ("原文", "应为 JSON 对象"),
            ({"ja": "　 ", "zh": "译文"}, "的 ja"),
            ({"ja": [], "zh": "译文"}, "的 ja"),
            ({"zh": "译文"}, "的 ja"),
            ({"ja": "原文", "zh": ""}, "的 zh"),
            ({"ja": "原文", "zh": ["译文", "　"]}, "的 zh"),
            ({"ja": "原文", "zh": 1}, "的 zh"),
            ({"ja": "原文", "zh": "译文", "note": None}, "的 note"),
            ({"ja": "原文", "zh": "\ud800"}, "的 zh 含无法用 UTF-8 表示的字符"),
            ({"ja": "原文", "zh": "译文", "typo": 1}, "有未知字段.*typo"),
            ({"ja": ["字", "ジャ　ニナ"], "zh": "译文"}, "的 ja 写法.*与第 1 条重复"),
        ]:
            with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, f"第 2 条{message}"):
                validate_terms(_table([{"ja": "ジャニナ", "zh": "约阿尼纳"}, entry]))

    def test_bad_json_and_encoding_identify_the_file(self):
        self.path.parent.mkdir()
        for content, message in [(b"{", "JSON 格式有误.*第 1 行"), (b"\xff", "UTF-8")]:
            self.path.write_bytes(content)
            with self.subTest(content=content), self.assertRaisesRegex(ValueError, f"terms.json.*{message}"):
                load_terms(self.path)


class TermCheckTests(unittest.TestCase):
    def test_counts_paired_groups_and_matches_other_table_entries(self):
        first = Document("S01E01")
        _group(first, "hidden", "ジャニナ", "没有", hidden=True)
        _group(first, "unpaired", "ジャニナ")
        _group(first, "comment", "ジャニナ", "约阿尼纳", comment=True)
        _group(first, "multi", (r"ジャ{\i1}　ニ", r"\hナと伯爵（ヤニナ）"), "雅尼納和伯爵")
        _group(first, "ok", "ヤニナ", (r"{\b1}約阿", "尼　納"), kind="song")
        _group(first, "no-Japanese-conversion", "东京", "错")
        _group(first, "tag-is-not-text", r"{\fn東京}地名", "错")
        group = _group(first, "no-reading", "地名", "错")
        mid = group.members[0]
        first.annotations["ruby"] = Annotation("ruby", "ruby", mid, [{"ins": f"ins-{mid}", "a": 0, "b": 2}],
                                               "地名", "東京")
        second = Document("S01E02")
        _group(second, "sign", "伯爵", "领主", kind="sign", start=3599995)
        before = deepcopy((first, second))

        issues, summaries = check_terms(TABLE, [(first.episode, first), (second.episode, second), ("未合并", None)])

        self.assertEqual(issues, [
            {"episode": "S01E01", "row": 4, "group": "multi", "time": "1:31.82", "ja": "ジャニナ",
             "expected": ["约阿尼纳"], "found": [{"ja": ["伯爵"], "zh": "伯爵"}, {"ja": ["ヤニーナ"], "zh": "雅尼納"}],
             "original": "ジャ　ニ\n ナと伯爵（ヤニナ）", "translation": "雅尼納和伯爵", "note": "地名"},
            {"episode": "S01E02", "row": 1, "group": "sign", "time": "1:00:00.00", "ja": "伯爵",
             "expected": ["伯爵", "公爵"], "found": [], "original": "伯爵", "translation": "领主", "note": ""},
        ])
        self.assertEqual([(row["total"], row["consistent"], row["inconsistent"]) for row in summaries],
                         [(2, 1, 1), (2, 1, 1), (0, 0, 0), (0, 0, 0)])
        self.assertEqual((first, second), before)

    def test_review_includes_all_findings_and_group_notes(self):
        doc = Document("S01E01")
        _group(doc, "first", "ジャニナと伯爵", "雅尼納")
        _group(doc, "sign", "ヤニナ", "地名", kind="sign")
        _group(doc, "good", "伯爵", "公爵", kind="song")
        md, jl = build_packet(doc, episode=doc.episode, terms=TABLE)
        title = md.index("## 待确认问题")
        subtitles = md.index("## 字幕")
        issue = "原文「ジャニナ」，译文应作「约阿尼纳」，现在写作「雅尼納」（另一条术语）"
        self.assertIn(f"- #1 · 1:31.82：{issue}", md[title:subtitles])
        self.assertIn(f"- ⚠ {issue}", md[subtitles:])
        first, sign, good = map(json.loads, jl.splitlines())
        self.assertEqual(first["notes"], [issue, "原文「伯爵」，译文应作「伯爵」／「公爵」，现在写作「雅尼納」（另一条术语）"])
        self.assertEqual(sign["group"], "sign")
        self.assertIn("现在没有这个写法", sign["notes"][0])
        self.assertNotIn("notes", good)

    def test_review_cancellation_interrupts_term_scan(self):
        doc = Document("S01E01")
        for n in range(10):
            _group(doc, str(n), "ジャニナ", "地名")
        checks = 0

        def cancel():
            nonlocal checks
            checks += 1
            if checks == 4:
                raise CancelledError()

        with self.assertRaises(CancelledError):
            build_packet(doc, episode=doc.episode, terms=TABLE, check_cancelled=cancel)
        self.assertEqual(checks, 4)

    def test_packet_is_byte_identical_without_a_table_or_findings(self):
        doc = _baseline_document()
        baseline = build_packet(doc, episode=doc.episode)
        # Captured by the pre-terminology implementation on this exact document.
        self.assertEqual(tuple(hashlib.sha256(text.encode("utf-8")).hexdigest() for text in baseline),
                         ("9d4abcd869493aecd75d7272bf286d86ef7c3c0f4c75ae6c085ead4f3156e5b1",
                          "d990ecf59dfb5dd24dc3b8a50e90ab256bf281c144be3e178a108f8ca6b704c0"))
        with TemporaryDirectory() as folder:
            path = Path(folder) / TERMS_PATH
            for terms in (load_terms(path), (), TABLE):
                with self.subTest(terms=terms):
                    actual = build_packet(doc, episode=doc.episode, terms=terms)
                    self.assertEqual(tuple(text.encode("utf-8") for text in actual),
                                     tuple(text.encode("utf-8") for text in baseline))


class TermCLITests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Project.create(Path(folder.name) / "术语.DuoSub", "术语")
        for number, spelling in [(1, "雅尼納"), (2, "約阿尼納")]:
            episode = self.project.add_episode(f"S01E{number:02d}", number=number)
            episode.document = Document(episode.id)
            _group(episode.document, f"g{number}", "ジャニナ", spelling)
            episode.save()
        self.path = self.project.root / TERMS_PATH
        save_terms(self.path, TABLE)
        self.before = _project_files(self.project.root)

    def cli(self, *args):
        return _cli("terms", str(self.project.root), *args, module=False)

    def test_json_reports_inconsistencies_and_every_term_then_version_summary(self):
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        *rows, summary = result.stdout.splitlines()
        issue, *summaries = map(json.loads, rows)
        self.assertEqual((issue["kind"], issue["episode"], issue["row"], issue["group"]),
                         ("term", "S01E01", 1, "g1"))
        self.assertEqual(issue["found"], [{"ja": ["ヤニーナ"], "zh": "雅尼納"}])
        self.assertEqual([row["kind"] for row in summaries], ["term_summary"] * 4)
        self.assertEqual([row["total"] for row in summaries], [2, 0, 0, 0])
        self.assertRegex(summary, r"^# 1 处不一致（涉及 1 条术语）· 术语表 4 条 · DuoSub .+ \(source_sha [0-9a-f]{12}\)$")
        self.assertEqual(_project_files(self.project.root), self.before)

    def test_filters_and_deduplicates_episode_selectors_and_supports_human(self):
        clean = self.cli("--episode", "2", "--episode", "E02", "--episode", "S01E02")
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertEqual(json.loads(clean.stdout.splitlines()[0])["total"], 1)
        human = self.cli("--episode", "E01", "--human")
        self.assertEqual(human.returncode, 1, human.stdout + human.stderr)
        self.assertIn("S01E01 第 1 行 · g1 · 1:31.82：原文「ジャニナ」", human.stdout)
        self.assertIn("出现 1 组 · 一致 0 组 · 不一致 1 组", human.stdout)
        self.assertEqual(_project_files(self.project.root), self.before)

    def test_missing_invalid_and_empty_tables(self):
        self.path.unlink()
        missing = self.cli()
        self.assertEqual(missing.returncode, 2, missing.stdout + missing.stderr)
        self.assertIn("没有术语表", missing.stderr)
        self.path.write_text(json.dumps(_table([{"ja": "原文", "zh": []}]), ensure_ascii=False), encoding="utf-8")
        invalid = self.cli()
        self.assertEqual(invalid.returncode, 2, invalid.stdout + invalid.stderr)
        self.assertIn("第 1 条的 zh", invalid.stderr)
        save_terms(self.path, ())
        empty = self.cli()
        self.assertEqual(empty.returncode, 0, empty.stdout + empty.stderr)
        self.assertEqual(len(empty.stdout.splitlines()), 1)
        self.assertIn("术语表 0 条", empty.stdout)
