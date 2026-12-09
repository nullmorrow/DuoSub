"""Display confidence for timing suggestions without changing their times."""
from collections.abc import Collection
from dataclasses import dataclass


OUTWARD_MS = 200
TIER_LABELS = {"high": "高", "medium": "中", "low": "低"}


@dataclass(frozen=True)
class Confidence:
    tier: str
    reason: str

    @property
    def label(self) -> str:
        return TIER_LABELS[self.tier]

    def text(self) -> str:
        return self.label if self.tier == "high" else f"{self.label}：{self.reason}"


def suggestion_confidence(source: str, flags: Collection[str], current: tuple[int, int],
                          suggested: tuple[int | None, int | None]) -> Confidence:
    reasons = []
    if source == "energy":
        reasons.append("没有按台词对齐，按人声能量估计")
    else:
        if "disagree" in flags:
            reasons.append("两种识别不一致")
        if "one_model" in flags:
            reasons.append("只有一种识别找到这句")
    low = bool(reasons)

    if source != "energy" and "widened" in flags:
        reasons.append("对齐时加宽了搜索范围")
    current_start, current_end = current
    start, end = suggested
    if start is not None and (outward := current_start - start) > OUTWARD_MS:
        reasons.append(f"开始往前扩了 {outward} 毫秒")
    if end is not None and (outward := end - current_end) > OUTWARD_MS:
        reasons.append(f"结束往后扩了 {outward} 毫秒")

    if reasons:
        return Confidence("low" if low else "medium", "、".join(reasons))
    return Confidence("high", "两种识别一致，建议没有往外扩超过 200 毫秒")
