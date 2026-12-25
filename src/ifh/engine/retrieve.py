"""历史处置先例检索。

当前是**确定性基线**（精确报文摘要 + 精确错误码 + 实体 + 关键词），模型不可达时也能跑完。
三路融合打分（语义 / BM25 / 实体加权）与阈值纪律在任务 10 与 38 接入，
届时本模块仍作为「阈值先于融合」的兜底分支保留。

两条纪律：

- **先卡阈值，再排序**：低于阈值的候选直接淘汰，不进结果（口径同源产品默认 threshold）。
- **四过滤面**：接口码 / 标准化错误码 / 关键词 / 批次，前三个可组合。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ifh.models import FaultFact

#: 检索阈值：低于此分的候选不展示（先卡阈值，后融合排序）。
MIN_SCORE_THRESHOLD = 0.3

#: 报文摘要精确命中——同一份请求报同一个错，是最强的复发信号。
SCORE_DIGEST = 1.0
#: 标准化错误码精确命中（同一接口同一错）。
SCORE_ERROR_CODE = 0.85
#: 实体命中（同一接口）。
SCORE_ENTITY = 0.5
#: 关键词命中的上限（覆盖率 × 0.5）。
SCORE_KEYWORD_MAX = 0.5


@dataclass(frozen=True)
class RetrievalHit:
    """一条命中记录：事实 + 分数 + 命中理由（理由进依据卡，便于人工复核）。"""

    fact: FaultFact
    score: float
    reasons: List[str] = field(default_factory=list)


def _tokenize(text: str) -> List[str]:
    """中文按字 + 英文按词切分，够用即可（本轮不做 FTS5 中文分词，任务 34 承接）。"""
    tokens: List[str] = []
    buf = ""
    for ch in text or "":
        if ch.isascii() and (ch.isalnum() or ch in "_-"):
            buf += ch
            continue
        if buf:
            tokens.append(buf.lower())
            buf = ""
        if ch.strip():
            tokens.append(ch)
    if buf:
        tokens.append(buf.lower())
    return tokens


def _keyword_score(keyword: str, fact: FaultFact) -> float:
    if not keyword:
        return 0.0
    want = set(_tokenize(keyword))
    if not want:
        return 0.0
    haystack = set(_tokenize(f"{fact.interface_code} {fact.normalized_error_code} {fact.error_text}"))
    if not haystack:
        return 0.0
    covered = want & haystack
    if not covered:
        return 0.0
    return SCORE_KEYWORD_MAX * (len(covered) / len(want))


def search_facts(
    facts: Sequence[FaultFact],
    *,
    interface_code: Optional[str] = None,
    normalized_error_code: Optional[str] = None,
    keyword: Optional[str] = None,
    batch_date: Optional[str] = None,
    payload_digest: Optional[str] = None,
    source_kind: Optional[str] = None,
    card_eligible: Optional[bool] = None,
    top_k: int = 5,
    threshold: float = MIN_SCORE_THRESHOLD,
) -> List[RetrievalHit]:
    """按四过滤面检索历史处置先例，返回排序后的命中列表。

    排序口径：分数降序 → 事件时间降序 → `source_line` 升序（同分时稳定）。

    附加过滤面（任务 19 起）：

    - ``source_kind``：按来源类型过滤（file_drop / db_view / api_pull / manual），
      人工补录与自动采集写同一张事实表，靠这个字段区分；
    - ``card_eligible``：True 只看可出卡事实；None 不过滤（内部检索可见出处缺失的补录）。
    """
    hits: List[RetrievalHit] = []
    for fact in facts:
        if interface_code and fact.interface_code != interface_code:
            continue
        if normalized_error_code and fact.normalized_error_code != normalized_error_code:
            continue
        if batch_date and fact.batch_date != batch_date:
            continue
        if source_kind and fact.source_kind != source_kind:
            continue
        if card_eligible is not None and fact.card_eligible != card_eligible:
            continue

        reasons: List[str] = []
        score = 0.0
        if payload_digest and fact.payload_digest == payload_digest:
            score = SCORE_DIGEST
            reasons.append("报文摘要精确命中")
        if fact.normalized_error_code and fact.normalized_error_code == normalized_error_code:
            score = max(score, SCORE_ERROR_CODE)
            reasons.append("标准化错误码精确命中")
        if fact.interface_code and interface_code and fact.interface_code == interface_code:
            score = max(score, SCORE_ENTITY)
            reasons.append("接口码命中")
        keyword_score = _keyword_score(keyword or "", fact)
        if keyword_score > 0:
            score = max(score, keyword_score)
            reasons.append("关键词命中")

        if score < threshold:
            continue
        hits.append(RetrievalHit(fact=fact, score=round(score, 4), reasons=reasons))

    # 排序口径：分数降序 → 事件时间**倒序**（新的事实在前，近期优先）→
    # source_line 升序（同分时稳定）。三趟稳定排序实现字符串倒序
    # （Python 排序键无法对字符串取反）。
    hits.sort(key=lambda h: h.fact.source_line)
    hits.sort(key=lambda h: h.fact.event_time, reverse=True)
    hits.sort(key=lambda h: -h.score)
    return hits[:top_k] if top_k and top_k > 0 else hits


def count_recurrence(facts: Iterable[FaultFact], interface_code: str, normalized_error_code: str) -> int:
    """同接口 + 同标准化错误码的出现次数（复发次数）。"""
    return sum(
        1
        for f in facts
        if f.interface_code == interface_code and f.normalized_error_code == normalized_error_code
    )


def group_key(fact: FaultFact) -> str:
    """归簇辅助键：接口码 + 标准化错误码（权威实体是接口码 + 报文摘要，见任务 29）。"""
    return f"{fact.interface_code}|{fact.normalized_error_code}"


def index_by_group(facts: Sequence[FaultFact]) -> Dict[str, List[FaultFact]]:
    """按归簇辅助键分组，供依据卡统计复发与时间跨度。"""
    grouped: Dict[str, List[FaultFact]] = {}
    for fact in facts:
        grouped.setdefault(group_key(fact), []).append(fact)
    return grouped


# ============================================================ 三路融合检索入口（任务 10）

#: 三路上限与融合分母（任务 38）：max_possible 按三路上限计算。
SEMANTIC_CHANNEL_MAX = 1.0
BM25_CHANNEL_MAX = 1.0
ENTITY_CHANNEL_MAX = 0.5  # 与 entity_link.ENTITY_BOOST_CAP 同值（上限 0.5 纪律）
MAX_POSSIBLE = SEMANTIC_CHANNEL_MAX + BM25_CHANNEL_MAX + ENTITY_CHANNEL_MAX  # 2.5

#: 语义阈值纪律（任务 38，照源产品「threshold 先于 score blending」）：
#: 语义分低于阈值直接淘汰，不进入融合——顺序反了就会拉出不相关事实。
#: 与任务 1 的 MIN_SCORE_THRESHOLD 同口径（0.3），登记 cluster.THRESHOLD_REGISTRY。
SEMANTIC_GATE_THRESHOLD = 0.3

#: 融合分支标注。
BRANCH_FUSED = "三路融合"
BRANCH_LEXICAL_ENTITY = "纯词法+实体（本次未用语义）"

@dataclass(frozen=True)
class FusedHit:
    """统一检索入口的一条命中：事实 + 暂定分 + 三路通道分。

    ``channel_scores`` 三路独立打分通道：

    - ``bm25``：词法通道（FTS5 归一分 或 内存关键词覆盖率，0–1）；
    - ``semantic``：语义通道（0–1；**None＝通道不可用**，不是 0 分）；
    - ``entity``：实体加权通道（0–0.5，上限截断）。

    ``score`` 为融合分（任务 38：combined = min((semantic + bm25 + entity) /
    max_possible, 1.0)，语义不可用时走纯词法+实体分支）；``baseline_score``
    保留确定性基线分供任务 41 的召回基线对拍。
    """

    fact: FaultFact
    score: float
    reasons: List[str]
    channel_scores: Dict[str, Optional[float]]
    baseline_score: float = 0.0
    branch: str = BRANCH_FUSED
    recency_weight: float = 1.0  # 时序衰减权重（任务 58：只作用排序分，不动展示时间）

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fact_id": self.fact.fact_id,
            "interface_code": self.fact.interface_code,
            "normalized_error_code": self.fact.normalized_error_code,
            "score": round(self.score, 4),
            "baseline_score": round(self.baseline_score, 4),
            "channel_scores": {k: (round(v, 4) if v is not None else None)
                               for k, v in self.channel_scores.items()},
            "reasons": list(self.reasons),
            "branch": self.branch,
            "recency_weight": round(self.recency_weight, 4),
        }


def fuse_channel_scores(channel_scores: Mapping[str, Optional[float]]) -> Tuple[float, str]:
    """三路融合公式（照抄源产品 score_and_rank 口径，载体换 FTS5）。

    - 语义可用：``combined = min((semantic + bm25 + entity) / max_possible, 1.0)``；
    - 语义不可用（None）：走「纯词法 + 实体」分支
      ``combined = min((bm25 + entity) / (bm25上限 + 实体上限), 1.0)``，
      并标注「本次未用语义」——**不可用不按 0 分参与融合**（0 分是「算出来
      不相关」，None 是「算不出」，两者待遇不同）。

    返回 (融合分, 分支标注)。融合值恒在 0–1。
    """
    bm25 = float(channel_scores.get("bm25") or 0.0)
    entity = float(channel_scores.get("entity") or 0.0)
    semantic = channel_scores.get("semantic")
    if semantic is None:
        combined = min((bm25 + entity) / (BM25_CHANNEL_MAX + ENTITY_CHANNEL_MAX), 1.0)
        return combined, BRANCH_LEXICAL_ENTITY
    combined = min((float(semantic) + bm25 + entity) / MAX_POSSIBLE, 1.0)
    return combined, BRANCH_FUSED


def _keyword_coverage(keyword: str, fact: FaultFact) -> float:
    """内存词法通道：关键词覆盖率 0–1（无 FTS5 时的降级口径）。"""
    if not keyword:
        return 0.0
    want = set(_tokenize(keyword))
    if not want:
        return 0.0
    haystack = set(_tokenize(f"{fact.interface_code} {fact.normalized_error_code} {fact.error_text}"))
    if not haystack:
        return 0.0
    return len(want & haystack) / len(want)


def search_fused(
    facts: Sequence[FaultFact],
    *,
    interface_code: Optional[str] = None,
    normalized_error_code: Optional[str] = None,
    keyword: Optional[str] = None,
    batch_date: Optional[str] = None,
    payload_digest: Optional[str] = None,
    top_k: int = 5,
    threshold: float = MIN_SCORE_THRESHOLD,
    store: Any = None,
    semantic_scorer: Any = None,
    use_recency: bool = True,
    now: Optional[Any] = None,
) -> List[FusedHit]:
    """统一检索入口：四过滤面 + top-k，三路打分接入，返回排序后的候选事实。

    - 过滤面：接口码 / 标准化错误码 / 关键词 / 批次（前三个可组合，另支持摘要精确）；
    - 阈值纪律沿用任务 1：先卡阈值再返回（低于阈值直接淘汰，不进结果）；
    - 语义闸门（任务 38）：语义分低于阈值直接淘汰，不进融合；
    - 排序口径（任务 58）：融合分 × 时序衰减权重 降序 → 事件时间降序 →
      source_line 升序（同分稳定）；``use_recency=False`` 时按纯融合分排
      （任务 41 的通道对拍用）；衰减只动排序分，依据卡展示时间不改动；
    - ``store`` 提供时用 FTS5 归一分作 bm25 通道；``semantic_scorer`` 提供时
      接入语义通道（不可用 → None，融合层任务 38 按「本次未用语义」处理）。
    """
    from ifh.engine.entity_link import entity_boost, link_fact_entities
    from ifh.engine.recency import recency_weight as _recency_weight

    base_hits = search_facts(
        facts,
        interface_code=interface_code,
        normalized_error_code=normalized_error_code,
        keyword=keyword,
        batch_date=batch_date,
        payload_digest=payload_digest,
        top_k=0,  # 先取全量再统一排序截断
        threshold=threshold,
    )

    # FTS5 通道：一次查询拿全部命中的归一分，按 fact_id 映射
    fts_scores: Dict[str, float] = {}
    if store is not None and keyword:
        for row in store.fts_search(keyword, limit=10_000):
            fts_scores[str(row.get("fact_id"))] = float(row.get("normalized_score", 0.0))

    query_entities = {
        name: value for name, value in (
            ("interface_code", interface_code),
        ) if value
    }

    enriched: List[FusedHit] = []
    for hit in base_hits:
        fact = hit.fact
        # 词法通道：有 FTS5 用归一分，否则内存覆盖率
        if fts_scores:
            bm25_channel = fts_scores.get(fact.fact_id, 0.0)
        else:
            bm25_channel = _keyword_coverage(keyword or "", fact)
        # 语义通道：不可用 → None（不是 0）
        semantic_channel: Optional[float] = None
        if semantic_scorer is not None and (keyword or fact.error_text):
            semantic_channel = semantic_scorer.score(
                keyword or "", f"{fact.error_text} {fact.summary}".strip(),
            )
        # 实体通道：查询实体与事实实体命中加权（上限 0.5）
        entity_channel = entity_boost(query_entities, link_fact_entities(fact.to_dict())).boost

        # 阈值纪律（任务 38）：语义分低于阈值直接淘汰，不进入融合
        # ——顺序反了就会「语义不相关却被词法命中拉上来」。
        if semantic_channel is not None and semantic_channel < SEMANTIC_GATE_THRESHOLD:
            continue

        reasons = list(hit.reasons)
        if semantic_channel is None and semantic_scorer is not None:
            reasons.append("语义通道不可用（本次未用语义）")

        combined, branch = fuse_channel_scores({
            "bm25": bm25_channel,
            "semantic": semantic_channel,
            "entity": entity_channel,
        })
        # 近期优先（任务 58）：衰减权重只乘排序分，展示时间保持原始值
        weight = _recency_weight(fact.event_time, now=now) if use_recency else 1.0
        enriched.append(
            FusedHit(
                fact=fact,
                score=combined * weight,
                baseline_score=hit.score,
                reasons=reasons,
                channel_scores={
                    "bm25": bm25_channel,
                    "semantic": semantic_channel,
                    "entity": entity_channel,
                },
                branch=branch,
                recency_weight=weight,
            ),
        )

    # 排序口径：融合分降序 → 事件时间倒序 → source_line 升序（稳定）
    enriched.sort(key=lambda h: h.fact.source_line)
    enriched.sort(key=lambda h: h.fact.event_time, reverse=True)
    enriched.sort(key=lambda h: -h.score)
    return enriched[:top_k] if top_k and top_k > 0 else enriched


def build_cards_from_query(
    facts: Sequence[FaultFact],
    *,
    interface_code: Optional[str] = None,
    normalized_error_code: Optional[str] = None,
    keyword: Optional[str] = None,
    batch_date: Optional[str] = None,
    top_k: int = 5,
    threshold: float = MIN_SCORE_THRESHOLD,
    store: Any = None,
    semantic_scorer: Any = None,
    degraded: Optional[bool] = None,
) -> Tuple[List[FusedHit], List[Any], Dict[str, Any]]:
    """依据卡主路径：统一检索 → 命中 → 组装依据卡 → 查询摘要。

    返回 (hits, cards, query_summary)。cards 里每条结论都带 (source_ref,
    source_line)（R1），缺出处的结论被剔除并计入 unusable_conclusions。

    ``threshold`` 默认 MIN_SCORE_THRESHOLD（先卡阈值再排序）；台账导出等
    「全量先例」场景可传 0.0 让全部事实成簇（口径不变，只是不设相关门槛）。
    """
    from ifh.engine.evidence import build_evidence_cards, no_precedent_note

    hits = search_fused(
        facts,
        interface_code=interface_code,
        normalized_error_code=normalized_error_code,
        keyword=keyword,
        batch_date=batch_date,
        top_k=top_k,
        threshold=threshold,
        store=store,
        semantic_scorer=semantic_scorer,
    )
    if degraded is None:
        degraded = semantic_scorer is None or any(
            hit.channel_scores.get("semantic") is None for hit in hits
        )
    cards = build_evidence_cards(hits, facts, top_k=top_k, degraded=degraded)
    query_summary = {
        "interface_code": interface_code,
        "normalized_error_code": normalized_error_code,
        "keyword": keyword,
        "batch_date": batch_date,
        "top_k": top_k,
        "hit_count": len(hits),
        "card_count": len(cards),
        "no_precedent": not hits,
        "no_precedent_note": no_precedent_note() if not hits else None,
        "degraded": degraded,
    }
    return hits, cards, query_summary
