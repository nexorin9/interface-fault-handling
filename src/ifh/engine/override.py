"""人工推翻与改判的交互契约（推翻必须带理由）。

人工推翻是产品的一部分而不是例外（spec.md §3 输出闭环：人工推翻的归簇结论回流成
负样本，进入金标准迭代）。本模块定义推翻/改判的数据结构与不变量：

- **推翻必须带理由**：理由类别为固定枚举（错误归并 / 错误拆分 / 无关 / 根因描述不准）
  + 自由文本两层——枚举用于统计与金标准归类，自由文本保留现场原话；
- **推翻不删除原事实**：事实层只增不改（R7），推翻只追加归属状态与推翻记录；
- **改判保留原簇归属**：把一条事实移到另一簇时，原簇归属记录保留在历史账里，
  两个簇的归属都可追溯；
- **处置人只落工号占位**：含中文姓名拒收（与人工补录同一纪律）；
- 推翻记录是任务 27 负样本回流通道的输入。
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Dict, List, Optional, Sequence

from ifh.redaction import is_valid_staff_id, redact_text

_CST = timezone(timedelta(hours=8))


class OverrideReason(str, Enum):
    """推翻/改判理由类别（固定枚举，用于统计与金标准归类）。"""

    WRONG_MERGE = "错误归并"          # 不该并的被并了
    WRONG_SPLIT = "错误拆分"          # 该并的被拆开了
    UNRELATED = "无关"                # 与故障处置无关（误报）
    ROOT_CAUSE_INACCURATE = "根因描述不准"  # 归簇对但根因写得不准


#: 理由类别枚举清单（界面下拉与统计口径共用）。
REASON_CATEGORIES: tuple = tuple(reason.value for reason in OverrideReason)


@dataclass(frozen=True)
class AttributionRecord:
    """一条事实的簇归属记录（历史账，只增不改）。"""

    fact_id: str
    cluster_id: str
    assigned_at: str
    source: str  # initial / override / reassign
    override_id: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "fact_id": self.fact_id,
            "cluster_id": self.cluster_id,
            "assigned_at": self.assigned_at,
            "source": self.source,
            "override_id": self.override_id,
        }


@dataclass(frozen=True)
class OverrideRecord:
    """一次人工推翻/改判的完整记录。"""

    override_id: str
    kind: str                    # 推翻 / 改判
    fact_ids: tuple              # 涉及的事实
    original_cluster_id: str     # 原簇
    target_cluster_id: str       # 改判目标簇（推翻为空串）
    reason_category: str         # 枚举值
    reason_text: str             # 自由文本（现场原话，入库前脱敏）
    overridden_by: str           # 处置人工号
    created_at: str

    def to_dict(self) -> Dict[str, object]:
        return {
            "override_id": self.override_id,
            "kind": self.kind,
            "fact_ids": list(self.fact_ids),
            "original_cluster_id": self.original_cluster_id,
            "target_cluster_id": self.target_cluster_id,
            "reason_category": self.reason_category,
            "reason_text": self.reason_text,
            "overridden_by": self.overridden_by,
            "created_at": self.created_at,
        }


class OverrideError(ValueError):
    """推翻/改判契约违反：缺理由、理由类别非法、处置人非工号等。"""


@dataclass
class ClusterLedger:
    """簇归属历史账（内存版；任务 32 落 SQLite 操作账表，任务 13 接审计）。

    只增不改：每次归属变化追加一条 AttributionRecord，原记录保留。
    """

    _history: List[AttributionRecord] = field(default_factory=list)
    _overrides: List[OverrideRecord] = field(default_factory=list)

    def assign_initial(self, fact_id: str, cluster_id: str, *, at: Optional[str] = None) -> None:
        self._history.append(
            AttributionRecord(fact_id, cluster_id, at or _now(), "initial"),
        )

    def history_of(self, fact_id: str) -> List[AttributionRecord]:
        return [record for record in self._history if record.fact_id == fact_id]

    def current_cluster_of(self, fact_id: str) -> str:
        history = self.history_of(fact_id)
        return history[-1].cluster_id if history else ""

    def all_overrides(self) -> List[OverrideRecord]:
        return list(self._overrides)


def _now() -> str:
    return datetime.now(_CST).isoformat()


def _make_override_id() -> str:
    return f"ovr-{uuid.uuid4().hex[:12]}"


def validate_override_inputs(
    *,
    reason_category: str,
    reason_text: str,
    overridden_by: str,
) -> str:
    """校验推翻/改判输入；返回脱敏后的理由文本。违约抛 OverrideError。"""
    if reason_category not in REASON_CATEGORIES:
        raise OverrideError(
            f"理由类别 {reason_category!r} 不在固定枚举内（{'/'.join(REASON_CATEGORIES)}）",
        )
    text = (reason_text or "").strip()
    if not text:
        raise OverrideError("推翻/改判必须带理由：自由文本不得为空（现场原话保留）")
    if not is_valid_staff_id(overridden_by):
        raise OverrideError(
            "推翻/改判人必须是工号占位（只落工号不落姓名，含中文拒收；原值不落记录）",
        )
    return redact_text(text)


def override_cluster(
    ledger: ClusterLedger,
    *,
    fact_ids: Sequence[str],
    original_cluster_id: str,
    reason_category: str,
    reason_text: str,
    overridden_by: str,
    at: Optional[str] = None,
) -> OverrideRecord:
    """人工推翻一个簇的归并结论。

    推翻**不删除原事实**：事实层不动，只在归属账上追加「已推翻」状态与推翻记录；
    原簇归属记录保留（可追溯当初凭什么被认下来）。
    """
    if not fact_ids:
        raise OverrideError("推翻必须指明涉及的事实")
    redacted = validate_override_inputs(
        reason_category=reason_category, reason_text=reason_text, overridden_by=overridden_by,
    )
    record = OverrideRecord(
        override_id=_make_override_id(),
        kind="推翻",
        fact_ids=tuple(fact_ids),
        original_cluster_id=original_cluster_id,
        target_cluster_id="",
        reason_category=reason_category,
        reason_text=redacted,
        overridden_by=overridden_by.strip(),
        created_at=at or _now(),
    )
    ledger._overrides.append(record)
    for fact_id in fact_ids:
        # 推翻不改归属指向，只追加一条带推翻引用的归属记录（历史可追溯）
        ledger._history.append(
            AttributionRecord(fact_id, original_cluster_id, record.created_at,
                              "override", override_id=record.override_id),
        )
    return record


def reassign_fact(
    ledger: ClusterLedger,
    *,
    fact_id: str,
    target_cluster_id: str,
    reason_category: str,
    reason_text: str,
    overridden_by: str,
    at: Optional[str] = None,
) -> OverrideRecord:
    """改判：把一条事实移到另一簇。

    移动的同时**保留原簇归属记录**——历史账里原簇与新簇的归属都可追溯，
    原事实不删除（只增不改，R7）。
    """
    if not fact_id:
        raise OverrideError("改判必须指明事实")
    if not target_cluster_id:
        raise OverrideError("改判必须指明目标簇")
    history = ledger.history_of(fact_id)
    if not history:
        raise OverrideError(f"事实 {fact_id} 没有簇归属历史，无法改判")
    original_cluster_id = history[-1].cluster_id
    if original_cluster_id == target_cluster_id:
        raise OverrideError("目标簇与原簇相同，不构成改判")

    redacted = validate_override_inputs(
        reason_category=reason_category, reason_text=reason_text, overridden_by=overridden_by,
    )
    record = OverrideRecord(
        override_id=_make_override_id(),
        kind="改判",
        fact_ids=(fact_id,),
        original_cluster_id=original_cluster_id,
        target_cluster_id=target_cluster_id,
        reason_category=reason_category,
        reason_text=redacted,
        overridden_by=overridden_by.strip(),
        created_at=at or _now(),
    )
    ledger._overrides.append(record)
    # 新簇归属追加；原簇归属记录保留在历史账（不删除）
    ledger._history.append(
        AttributionRecord(fact_id, target_cluster_id, record.created_at,
                          "reassign", override_id=record.override_id),
    )
    return record


def override_stats(overrides: Sequence[OverrideRecord]) -> Dict[str, int]:
    """按理由类别统计推翻/改判（枚举用于统计与金标准归类的落点）。"""
    stats: Dict[str, int] = {category: 0 for category in REASON_CATEGORIES}
    for record in overrides:
        stats[record.reason_category] = stats.get(record.reason_category, 0) + 1
    return stats