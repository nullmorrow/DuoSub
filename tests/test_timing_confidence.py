"""Confidence rules for aligned and energy-based timing suggestions."""
import unittest

from subkit.timing_confidence import OUTWARD_MS, TIER_LABELS, Confidence, suggestion_confidence


class TimingConfidenceTests(unittest.TestCase):
    def test_high_at_outward_boundary_on_both_edges(self):
        self.assertEqual(OUTWARD_MS, 200)
        confidence = suggestion_confidence("aligned", [], (1000, 3000), (800, 3200))
        self.assertEqual(confidence, Confidence("high", "两种识别一致，建议没有往外扩超过 200 毫秒"))

    def test_each_edge_over_outward_boundary_is_medium(self):
        for suggested, reason in (((799, 3200), "开始往前扩了 201 毫秒"),
                                  ((800, 3201), "结束往后扩了 201 毫秒")):
            with self.subTest(suggested=suggested):
                self.assertEqual(suggestion_confidence("aligned", [], (1000, 3000), suggested),
                                 Confidence("medium", reason))

    def test_large_inward_moves_and_unrelated_flags_are_high(self):
        confidence = suggestion_confidence("aligned", ["realigned"], (1000, 4000), (2000, 3000))
        self.assertEqual(confidence.tier, "high")

    def test_missing_suggested_edges_are_ignored(self):
        for suggested, expected in (((None, None), "high"), ((None, 3200), "high"), ((800, None), "high")):
            with self.subTest(suggested=suggested):
                self.assertEqual(suggestion_confidence("aligned", [], (1000, 3000), suggested).tier, expected)
        self.assertEqual(suggestion_confidence("aligned", [], (1000, 3000), (None, 3201)),
                         Confidence("medium", "结束往后扩了 201 毫秒"))
        self.assertEqual(suggestion_confidence("aligned", [], (1000, 3000), (799, None)),
                         Confidence("medium", "开始往前扩了 201 毫秒"))

    def test_each_recognition_flag_on_its_own(self):
        for flag, expected in (
                ("disagree", Confidence("low", "两种识别不一致")),
                ("one_model", Confidence("low", "只有一种识别找到这句")),
                ("widened", Confidence("medium", "对齐时加宽了搜索范围"))):
            with self.subTest(flag=flag):
                self.assertEqual(suggestion_confidence("aligned", [flag], (1000, 3000), (1000, 3000)),
                                 expected)

    def test_aligned_reasons_follow_fixed_order_and_low_takes_priority(self):
        confidence = suggestion_confidence("aligned", ["widened", "one_model", "disagree", "one_model"],
                                           (1000, 3000), (700, 3350))
        self.assertEqual(confidence, Confidence(
            "low", "两种识别不一致、只有一种识别找到这句、对齐时加宽了搜索范围、开始往前扩了 300 毫秒、结束往后扩了 350 毫秒"))

    def test_energy_ignores_flags_and_still_reports_outward_moves(self):
        flags = ["disagree", "one_model", "widened"]
        reason = "没有按台词对齐，按人声能量估计"
        self.assertEqual(suggestion_confidence("energy", flags, (1000, 3000), (800, 3200)),
                         Confidence("low", reason))
        self.assertEqual(suggestion_confidence("energy", flags, (1000, 3000), (700, 3350)),
                         Confidence("low", f"{reason}、开始往前扩了 300 毫秒、结束往后扩了 350 毫秒"))

    def test_label_and_text(self):
        self.assertEqual(TIER_LABELS, {"high": "高", "medium": "中", "low": "低"})
        for tier, label, text in (("high", "高", "高"), ("medium", "中", "中：原因"), ("low", "低", "低：原因")):
            with self.subTest(tier=tier):
                confidence = Confidence(tier, "原因")
                self.assertEqual(confidence.label, label)
                self.assertEqual(confidence.text(), text)


if __name__ == "__main__":
    unittest.main()
