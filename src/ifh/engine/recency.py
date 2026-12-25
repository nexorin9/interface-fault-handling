"""近期优先与时序衰减加权（三个月前的结论不如上周的适用）。

同一类故障，处置结论的适用性随时间衰减。本模块提供：

- **指数衰减加权**：``weight = floor + (1 - floor) × 0.5^(age_days / half_life)``
  ——半衰期与地板值写进配置常量并登记 ``cluster.THRESHOLD_REGISTRY``（可调、留痕）；
- **衰减只作用于排序分**：检索排序用 ``融合分 × 衰减权重``；依据卡里展示的
  事实时间（``occurred_at`` / ``event_time`` / 首发与最近出现时间）**不改动**——
  排序可以偏向新事实，展示必须是原始时间；
- **显式「只看最近 N 天」过滤**：与衰减加权叠加生效（先过滤后加权）；
- 边界行为写死：未来事件（时钟漂移/预排）权重 1.0；时间缺失/非法按地板值
  保守计（不知道多旧就按最旧待遇，不白给新分）；权重随年龄单调不增。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, List, Mapping, Optional, Sequence

_CST = timezone(timedelta(hours=8))

#: 衰减半衰期（天）：配置常量，改动须登记阈值登记表。
RECENCY_HALF_LIFE_DAYS = 30.0

#: 衰减地板值：权重不低于此值（很旧的事实保留基础适用度，不清零）。
RECENCY_FLOOR = 0.2


def _parse_event_time(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_CST)
    return parsed


def recency_weight(
    event_time: Any,
    *,
    now: Optional[datetime] = None,
    half_life_days: float = RECENCY_HALF_LIFE_DAYS,
    floor: float = RECENCY_FLOOR,
) -> float:
    """按事件时间的指数衰减权重（0–1]：越新越接近 1，越旧越接近地板值。"""
    reference = now or datetime.now(_CST)
    moment = _parse_event_time(event_time)
    if moment is None:
        # 时间缺失/非法：按地板值保守计（不白给新分）
        return floor
    age_days = (reference - moment).total_seconds() / 86400.0
    if age_days <= 0:
        # 未来事件（时钟漂移/预排计划）：最新待遇
        return 1.0
    decay = 0.5 ** (age_days / half_life_days)
    weight = floor + (1.0 - floor) * decay
    return max(floor, min(1.0, weight))


def apply_recency_ranking(hits: Sequence[Any], *, now: Optional[datetime] = None,
                          half_life_days: float = RECENCY_HALF_LIFE_DAYS,
                          floor: float = RECENCY_FLOOR) -> List[dict]:
    """给命中列表按事件时间衰减加权排序分（只动排序，不动展示时间）。

    命中对象需有 ``fact.event_time`` 与 ``score`` 属性（FusedHit 口径）；
    返回包装列表，每项含 ``hit`` / ``recency_weight`` / ``ranked_score``，
    按加权分降序 → 事件时间倒序 → source_line 升序稳定排序。原对象不改
    （FusedHit 是 frozen；展示时间保持原始值）。
    """
    decorated: List[dict] = []
    for hit in hits:
        weight = recency_weight(hit.fact.event_time, now=now,
                                half_life_days=half_life_days, floor=floor)
        decorated.append({
            "hit": hit,
            "recency_weight": weight,
            "ranked_score": hit.score * weight,
        })
    # 排序：加权分降序 → 事件时间倒序 → source_line 升序（稳定）
    # source_line 用 getattr 兜底：部分命中对象（测试替身/裁剪视图）没有该字段也不炸
    decorated.sort(key=lambda row: getattr(row["hit"].fact, "source_line", 0))
    decorated.sort(key=lambda row: getattr(row["hit"].fact, "event_time", "") or "", reverse=True)
    decorated.sort(key=lambda row: -row["ranked_score"])
    return decorated


def recent_days_filter(
    facts: Sequence[Mapping[str, Any]],
    days: int,
    *,
    now: Optional[datetime] = None,
) -> List[Mapping[str, Any]]:
    """显式「只看最近 N 天」过滤：事件时间不早于 now−N 天（含边界）。

    与衰减加权叠加生效：调用方先过滤再 ``apply_recency``。
    """
    if days <= 0:
        raise ValueError(f"天数必须为正整数：{days}")
    reference = now or datetime.now(_CST)
    cutoff = reference - timedelta(days=days)
    result: List[Mapping[str, Any]] = []
    for fact in facts:
        moment = _parse_event_time(fact.get("event_time"))
        if moment is None:
            continue  # 时间缺失不进「最近 N 天」
        if moment >= cutoff:
            result.append(fact)
    return result