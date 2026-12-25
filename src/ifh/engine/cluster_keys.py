"""归簇键三段退化与退化提示（厂商不给错误码字典时的兜底）。

厂商不给错误码字典是常态（plan.md §7 风险表）。归簇键按三段退化：

- **第 1 级** ``L1``：``(接口码, 标准化码, 摘要)`` —— 全键，口径最严；
- **第 2 级** ``L2``：``(接口码, 摘要)`` —— 标准化码缺失（空码/未知厂商码）时退化；
- **第 3 级** ``L3``：``(接口码, 错误文案标准串)`` —— 摘要也缺失时退化到文案口径。

退化纪律：

- 退化到哪一级必须**显式提示**（键级次写进产物与界面标注），不能让用户以为
  归并精度没变；
- 退化到第 3 级（仅文案标准串）时，**低置信簇一律标「需人工裁定」，不自动合并**
  ——文案口径的归并最容易把相似措辞的不同根因并到一起；
- 接口码缺失 → 无法归簇（交归属歧义/人工队列），不静默造键；
- 文案标准串与清洗层同一口径（``clean.normalize_fullwidth`` + 空白折叠 + casefold），
  避免同一文案切出两个键。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from ifh.engine.clean import normalize_fullwidth
from ifh.engine.normalize import NormalizeStatus, normalize_error_code

#: 键级次。
LEVEL_1 = "L1"
LEVEL_2 = "L2"
LEVEL_3 = "L3"
LEVEL_NONE = "L0"  # 无法归簇（接口码缺失）

LEVEL_LABELS: Dict[str, str] = {
    LEVEL_1: "第 1 级全键（接口码+标准化码+摘要）",
    LEVEL_2: "第 2 级退化键（接口码+摘要，标准化码缺失）",
    LEVEL_3: "第 3 级退化键（接口码+错误文案标准串，摘要缺失）",
    LEVEL_NONE: "无法归簇（接口码缺失，交人工/归属队列）",
}


def canonical_text(text: str) -> str:
    """错误文案标准串：全角半角统一 → 空白折叠 → ASCII casefold。"""
    normalized = normalize_fullwidth(text or "")
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized.casefold()


@dataclass(frozen=True)
class ClusterKey:
    """一条事实的归簇键结果。"""

    fact_ref: str
    key: str
    level: str
    reason: str = ""
    canonical: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {"fact_ref": self.fact_ref, "key": self.key,
                "level": self.level, "reason": self.reason, "canonical": self.canonical}


@dataclass
class ClusterGroup:
    """按归簇键分组后的簇。"""

    key: str
    level: str
    members: List[str] = field(default_factory=list)
    needs_human: bool = False
    note: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {"key": self.key, "level": self.level, "members": list(self.members),
                "needs_human": self.needs_human, "note": self.note}


@dataclass
class DegradeKeyResult:
    """一批事实的归簇键结果。"""

    keys: List[ClusterKey] = field(default_factory=list)
    groups: List[ClusterGroup] = field(default_factory=list)

    def level_distribution(self) -> Dict[str, int]:
        dist: Dict[str, int] = {LEVEL_1: 0, LEVEL_2: 0, LEVEL_3: 0, LEVEL_NONE: 0}
        for key in self.keys:
            dist[key.level] = dist.get(key.level, 0) + 1
        return dist

    def level_ratios(self) -> Dict[str, float]:
        total = len(self.keys)
        if not total:
            return {}
        dist = self.level_distribution()
        return {level: round(count / total, 4) for level, count in dist.items()}

    def summary(self) -> Dict[str, object]:
        return {
            "total": len(self.keys),
            "groups": len(self.groups),
            "level_distribution": self.level_distribution(),
            "level_ratios": self.level_ratios(),
            "needs_human_groups": sum(1 for g in self.groups if g.needs_human),
        }


def cluster_key_for(
    fact: Mapping[str, object],
    *,
    fact_ref: Optional[str] = None,
) -> ClusterKey:
    """单条事实的归簇键三段退化选择；记录当前生效级次与退化原因。"""
    ref = str(fact_ref or fact.get("fact_ref")
              or f"{fact.get('source_ref', '')}:{fact.get('source_line', '')}")
    interface = str(fact.get("interface_code") or "").strip()
    if not interface:
        return ClusterKey(fact_ref=ref, key="", level=LEVEL_NONE,
                          reason="接口码缺失，无法归簇；交归属歧义/人工队列，不静默造键")

    raw_code = str(fact.get("raw_error_code") or "").strip()
    error_text = str(fact.get("error_text") or "")
    normalized = normalize_error_code(raw_code, error_text)
    digest = str(fact.get("payload_digest") or "").strip()

    # 标准化码可用 = 精确命中或文案派生；未知厂商码/空码视为缺失（字典没覆盖）
    code_usable = normalized.status in (NormalizeStatus.EXACT.value, NormalizeStatus.DERIVED.value)
    code = normalized.normalized_error_code if code_usable else ""

    if code and digest:
        return ClusterKey(fact_ref=ref, key=f"{interface}|{code}|{digest}", level=LEVEL_1,
                          canonical=canonical_text(error_text))
    if digest:
        reason = "标准化码缺失（空码或未知厂商码），退化到第 2 级（接口码+摘要）"
        return ClusterKey(fact_ref=ref, key=f"{interface}|{digest}", level=LEVEL_2,
                          reason=reason, canonical=canonical_text(error_text))
    canonical = canonical_text(error_text)
    if not canonical:
        return ClusterKey(fact_ref=ref, key="", level=LEVEL_NONE,
                          reason="摘要与文案标准串均缺失，无法归簇", canonical=canonical)
    reason = "摘要缺失，退化到第 3 级（接口码+错误文案标准串）；低置信簇需人工裁定"
    return ClusterKey(fact_ref=ref, key=f"{interface}|{canonical}", level=LEVEL_3,
                      reason=reason, canonical=canonical)


def cluster_with_levels(facts: Sequence[Mapping[str, object]]) -> DegradeKeyResult:
    """按三段退化键对一批事实归簇，并给出级次分布与退化提示。"""
    result = DegradeKeyResult()
    by_key: Dict[Tuple[str, str], ClusterGroup] = {}
    for fact in facts:
        key_result = cluster_key_for(fact)
        result.keys.append(key_result)
        if key_result.level == LEVEL_NONE:
            continue
        group = by_key.get((key_result.key, key_result.level))
        if group is None:
            group = ClusterGroup(key=key_result.key, level=key_result.level)
            by_key[(key_result.key, key_result.level)] = group
        group.members.append(key_result.fact_ref)

    for group in by_key.values():
        if group.level == LEVEL_3:
            # 第 3 级退化：文案口径的归并最易误并，一律交人工裁定
            group.needs_human = True
            group.note = "本次归并处于第 3 级退化键（仅错误文案标准串），低置信，需人工裁定"
        else:
            group.note = f"本次归并处于{LEVEL_LABELS[group.level]}"

    result.groups = sorted(by_key.values(), key=lambda g: (g.level, g.key))
    return result