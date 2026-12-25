"""实体链接写时 + 实体加权读时（加权上限 0.5）。

第三路检索是实体加权（源产品纪律：entities are extracted, embedded, and linked
across memories for retrieval boosting；加权上限 0.5，避免实体命中压过语义把
不相关的事实拉上来）。本项目链接对象从「用户/会话」换成「接口码 / 调用方 /
报文形状」：

- **写时链接**：``interface_code`` / ``caller_system`` / ``payload_shape`` 作为
  实体写入事实表的实体列（任务 32 的 fault_facts 已含这三列；本模块给出统一的
  实体抽取与实体库口径）；
- **读时加权**：查询实体与候选事实实体命中即加权，**总加权上限 0.5**（截断）；
- **实体库阈值**：实体权重低于阈值（``ENTITY_MIN_WEIGHT``）不参与加权——
  弱实体（如批次日期）命中再多也不给分；
- 权重与阈值登记 ``cluster.THRESHOLD_REGISTRY``（改动留痕）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ifh.models import FaultFact

#: 实体权重表（实体类型 → 权重）。接口码是权威实体成分，权重最高；
#: 批次日期是弱实体（权重 0.05 < 阈值 0.1），命中不参与加权。
ENTITY_WEIGHTS: Dict[str, float] = {
    "interface_code": 0.5,
    "caller_system": 0.3,
    "payload_shape": 0.2,
    "batch_date": 0.05,
}

#: 实体库阈值：权重低于此值的实体不参与加权。
ENTITY_MIN_WEIGHT = 0.1

#: 读时实体加权上限（照源产品实体加权上限纪律）。
ENTITY_BOOST_CAP = 0.5

#: 参与链接的实体列（写时链接的抽取范围）。
ENTITY_COLUMNS: Tuple[str, ...] = ("interface_code", "caller_system", "payload_shape", "batch_date")


@dataclass
class EntityLink:
    """一条事实的写时链接结果。"""

    fact_ref: str
    entities: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"fact_ref": self.fact_ref, "entities": dict(self.entities)}


def _fact_ref(fact: Mapping[str, Any]) -> str:
    return str(fact.get("fact_ref") or fact.get("fact_id")
               or f"{fact.get('source_ref', '')}:{fact.get('source_line', '')}")


def link_fact_entities(fact: Mapping[str, Any]) -> EntityLink:
    """写时链接：从事实抽取实体（只收非空值；弱实体一并链接但读时按阈值过滤）。"""
    entities: Dict[str, str] = {}
    for column in ENTITY_COLUMNS:
        value = str(fact.get(column) or "").strip()
        if value:
            entities[column] = value
    return EntityLink(fact_ref=_fact_ref(fact), entities=entities)


def link_facts(facts: Sequence[Mapping[str, Any]]) -> List[EntityLink]:
    """批量写时链接（落库前调用；事实表实体列与实体库同口径）。"""
    return [link_fact_entities(fact) for fact in facts]


@dataclass
class BoostResult:
    """读时加权结果：加权值（已截断）+ 可解释理由。"""

    boost: float
    reasons: List[str] = field(default_factory=list)
    skipped_weak: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"boost": round(self.boost, 4), "reasons": list(self.reasons),
                "skipped_weak": list(self.skipped_weak)}


def entity_boost(
    query_entities: Mapping[str, str],
    candidate: EntityLink,
    *,
    cap: float = ENTITY_BOOST_CAP,
    min_weight: float = ENTITY_MIN_WEIGHT,
    weights: Optional[Mapping[str, float]] = None,
) -> BoostResult:
    """读时实体加权：命中实体权重求和，上限 ``cap`` 截断；弱实体不参与。

    ``query_entities`` / ``candidate.entities`` 的键为实体列名，值为实体取值；
    取值相等即命中。权重表与阈值可注入（测试与调参用），缺省走模块常量。
    """
    weight_table = dict(weights) if weights is not None else ENTITY_WEIGHTS
    total = 0.0
    reasons: List[str] = []
    skipped_weak: List[str] = []
    for column, value in query_entities.items():
        if not value:
            continue
        weight = weight_table.get(column, 0.0)
        if weight < min_weight:
            # 实体库阈值：弱实体命中再多也不参与加权
            if candidate.entities.get(column) == value:
                skipped_weak.append(column)
            continue
        if candidate.entities.get(column) == value:
            total += weight
            reasons.append(f"{column} 命中 +{weight}")
    boost = min(total, cap)
    if total > cap:
        reasons.append(f"加权触顶截断：{round(total, 4)} → {cap}")
    return BoostResult(boost=boost, reasons=reasons, skipped_weak=skipped_weak)


def boost_facts(
    query_entities: Mapping[str, str],
    facts: Sequence[Mapping[str, Any]],
    **kwargs: Any,
) -> List[Tuple[str, BoostResult]]:
    """批量读时加权：返回 [(fact_ref, BoostResult)]，保持输入顺序。"""
    results: List[Tuple[str, BoostResult]] = []
    for fact in facts:
        link = link_fact_entities(fact)
        results.append((link.fact_ref, entity_boost(query_entities, link, **kwargs)))
    return results


def fact_entity_columns(fact: FaultFact) -> Dict[str, str]:
    """FaultFact → 实体列字典（写时链接落库口径，与实体库一致）。"""
    data = fact.to_dict()
    return {column: str(data.get(column) or "") for column in ENTITY_COLUMNS}