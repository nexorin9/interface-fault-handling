"""判定内核 v1：确定性基线（精确码与摘要基线）。

在金标准（tests/gold/）上可证伪的第一版判定：错误码精确匹配（别名表标准化后）
+ 报文摘要一致性 + 先例处置记录（root_cause / cause_hint）的确定性比对。
模型增强（任务 8/9/22–30）在此之上叠加，本内核是模型不可达时的降级路径（spec §7）。

判定规则顺序（写死，改动须进阈值登记表留痕）：

1. **归属歧义**：采集层已标 ``attribution_ambiguous``；或同一报文摘要命中其他/多个
   接口码；或摘要缺失且同组先例存在多个不同摘要 → 「歧义-归属不明」交人工裁定，
   拒绝合并（权威实体＝接口码+报文摘要，错误码只作归簇辅助键）。
2. **字段缺失**：接口码 / 错误文案（且无码可派生）/ 事件时间 / 出处（source_ref+
   source_line）任一缺失 → 「拒判-字段缺失」，不静默补默认值（R1 溯源性）。
3. **非故障**：无厂商错误码且文案含重试自愈 / 健康检查 / 演练 / 计划内维护标记
   → 「拒绝-非故障」，不作为故障事件处置。
4. **无先例**：同接口 + 同标准化码无历史先例 → 「拒判-无先例」，显示
   「首次出现 · 无先例」并拒绝套用旧结论（R2）。
5. **口径冲突**：同簇先例之间 root_cause 互相矛盾 → 「冲突-口径不一致」待人工，
   不替人选边。
6. **拆分**：当前事件 cause_hint 与先例 cause_hint 不同（同码不同根因）→
   「拆分-不同根因」，不得自动合并。
7. **归簇**：以上皆非 → 归入最近先例的簇（候选簇只进「待确认」，人工逐簇勾选，
   模型与程序永不自动写回、永不自动推进状态）。

规则依据（R1–R8 对照见 spec.md §5）：R1 国卫医发〔2018〕8 号十八（二）第 4 条
（溯源性）；R2 国卫办医发〔2018〕14 号第九条（故障应急预案）；R5 跨措辞归并为
经验推断项，确定性基线只到「同码归簇 + hint 拆分」，语义归并交模型 + 人工闸门。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ifh.engine.normalize import normalize_error_code

#: 判定词表（与 tests/gold/ 夹具、tests/test_gold_matrix.py 共用）。
VERDICT_CLUSTER = "归簇"
VERDICT_NO_PRECEDENT = "拒判-无先例"
VERDICT_FIELD_MISSING = "拒判-字段缺失"
VERDICT_NOT_FAULT = "拒绝-非故障"
VERDICT_SPLIT = "拆分-不同根因"
VERDICT_CONFLICT = "冲突-口径不一致"
VERDICT_AMBIGUOUS = "歧义-归属不明"

VERDICTS: Tuple[str, ...] = (
    VERDICT_CLUSTER, VERDICT_NO_PRECEDENT, VERDICT_FIELD_MISSING, VERDICT_NOT_FAULT,
    VERDICT_SPLIT, VERDICT_CONFLICT, VERDICT_AMBIGUOUS,
)

#: 非故障标记词（与金标准 N09–N16 的文案口径一致；扩词须留痕进阈值登记表）。
#: 「重试成功」「重试后成功」两种现场写法都要覆盖（「自动重试后成功」中间隔了「后」字）。
NON_FAULT_MARKERS: Tuple[str, ...] = (
    "重试成功", "重试后成功", "自动恢复", "未影响业务", "演练", "计划内维护",
    "健康检查", "心跳", "探针", "重连成功",
)

#: 阈值登记表（任务 25 会把它扩成带生效日期与理由的完整登记）：
#: 判定内核 v1 不引入数值阈值——候选生成用「同接口 + 同标准化码」精确口径，
#: 歧义/冲突/拆分用先例处置记录的显式字段，全部可解释、无隐藏权重。
THRESHOLD_REGISTRY_NOTE = "内核 v1 为确定性精确匹配，无可调阈值；引入阈值须先登记依据文件+文号+条款+阈值"


@dataclass(frozen=True)
class Judgement:
    """一条金标准样例的判定结果。"""

    case_id: str
    verdict: str
    cluster_id: str
    normalized_error_code: str
    reasons: List[str] = field(default_factory=list)
    matched_prior_refs: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "verdict": self.verdict,
            "cluster_id": self.cluster_id,
            "normalized_error_code": self.normalized_error_code,
            "reasons": list(self.reasons),
            "matched_prior_refs": list(self.matched_prior_refs),
        }


def _norm(event: Mapping[str, Any]) -> Tuple[str, str]:
    """事件 → (标准化码, 标准化状态)。未知厂商码保留原值，不猜语义。"""
    raw = (event.get("raw_error_code") or "").strip()
    text = event.get("error_text") or ""
    result = normalize_error_code(raw, text)
    return result.normalized_error_code, result.status


def _field_gaps(current: Mapping[str, Any]) -> List[str]:
    """必填字段缺口（R1：出处缺失的结论不得展示）。"""
    gaps: List[str] = []
    if not (current.get("interface_code") or "").strip():
        gaps.append("interface_code")
    if not (current.get("error_text") or "").strip() and not (current.get("raw_error_code") or "").strip():
        gaps.append("error_text")
    if not (current.get("event_time") or "").strip():
        gaps.append("event_time")
    if not (current.get("source_ref") or "").strip():
        gaps.append("source_ref")
    if not current.get("source_line"):
        gaps.append("source_line")
    return gaps


def judge_case(
    case_id: str,
    current: Mapping[str, Any],
    priors: Sequence[Mapping[str, Any]],
) -> Judgement:
    """对一条金标准样例跑确定性基线判定。"""
    cur_code, cur_status = _norm(current)
    reasons: List[str] = [f"标准化码={cur_code or '（无）'}（{cur_status}）"]

    def verdict(v: str, reason: str, cluster_id: str = "", matched: Optional[List[str]] = None) -> Judgement:
        return Judgement(
            case_id=case_id, verdict=v, cluster_id=cluster_id,
            normalized_error_code=cur_code,
            reasons=reasons + [reason], matched_prior_refs=matched or [],
        )

    # 规则 1a：采集层已标归属歧义（接口码置空并标 ambiguous 的现场口径）
    if current.get("attribution_ambiguous"):
        return verdict(VERDICT_AMBIGUOUS, "采集层已标 attribution_ambiguous，交人工裁定，不自动归属")

    cur_iface = (current.get("interface_code") or "").strip()
    cur_digest = (current.get("payload_digest") or "").strip()

    # 候选先例：同接口 + 同标准化码（错误码是归簇辅助键，不单独定簇）
    candidates: List[Tuple[Mapping[str, Any], str]] = []
    for prior in priors:
        p_code, _ = _norm(prior)
        if cur_code and (prior.get("interface_code") or "").strip() == cur_iface and p_code == cur_code:
            candidates.append((prior, p_code))

    # 规则 1b：摘要跨接口矛盾 / 摘要缺失且组内多摘要 → 归属歧义
    if cur_digest:
        digest_ifaces = {
            (p.get("interface_code") or "").strip()
            for p in priors if (p.get("payload_digest") or "").strip() == cur_digest
        }
        if len(digest_ifaces) >= 2:
            return verdict(VERDICT_AMBIGUOUS,
                           f"同一报文摘要命中多个接口码（{'、'.join(sorted(digest_ifaces))}），拒绝合并")
        if digest_ifaces and cur_iface and cur_iface not in digest_ifaces:
            return verdict(VERDICT_AMBIGUOUS,
                           f"接口码（{cur_iface}）与报文摘要指向的接口（{'、'.join(sorted(digest_ifaces))}）矛盾")
    else:
        group_digests = {(p.get("payload_digest") or "").strip() for p, _ in candidates}
        group_digests.discard("")
        if len(group_digests) >= 2:
            return verdict(VERDICT_AMBIGUOUS,
                           "摘要缺失且同组先例存在多个不同摘要，禁止用空摘要合并不同事实")

    # 规则 2：字段缺失
    gaps = _field_gaps(current)
    if gaps:
        return verdict(VERDICT_FIELD_MISSING, f"必填字段缺失：{'、'.join(gaps)}，拒判不补默认值（R1）")

    # 规则 3：非故障（无厂商码 + 自愈/探针/演练标记）
    cur_raw = (current.get("raw_error_code") or "").strip()
    cur_text = current.get("error_text") or ""
    if not cur_raw:
        hit_markers = [m for m in NON_FAULT_MARKERS if m in cur_text]
        if hit_markers:
            return verdict(VERDICT_NOT_FAULT,
                           f"无错误码且命中标记 {'、'.join(hit_markers)}：非故障事件，拒绝处置")

    # 规则 4：无先例
    if not candidates:
        return verdict(VERDICT_NO_PRECEDENT,
                       "历史无同接口同标准化码先例：首次出现 · 无先例，拒绝套用旧结论（R2）")

    matched_refs = [(p.get("source_ref") or "") for p, _ in candidates]

    # 规则 5：口径冲突（同簇先例 root_cause 互相矛盾）
    causes = {(p.get("root_cause") or "").strip() for p, _ in candidates}
    causes.discard("")
    if len(causes) >= 2:
        return verdict(VERDICT_CONFLICT,
                       f"同簇先例处置口径矛盾（{'；'.join(sorted(causes))}），待人工裁定", matched=matched_refs)

    # 规则 6：拆分（同码不同根因：cause_hint 冲突）
    cur_hint = (current.get("cause_hint") or "").strip()
    if cur_hint:
        p_hints = {(p.get("cause_hint") or "").strip() for p, _ in candidates}
        p_hints.discard("")
        if p_hints and cur_hint not in p_hints:
            return verdict(VERDICT_SPLIT,
                           f"同码但根因线索不同（当前 {cur_hint} vs 先例 {'、'.join(sorted(p_hints))}），"
                           "不得自动合并，各自成簇候选交人工", matched=matched_refs)

    # 规则 7：归簇（取最近先例的簇号；候选簇只进待确认，人工逐簇勾选）
    latest = max(candidates, key=lambda pc: pc[0].get("event_time") or "")[0]
    cluster_id = (latest.get("cluster_id") or "").strip()
    return verdict(VERDICT_CLUSTER,
                   f"同接口同标准化码复发，归入先例簇 {cluster_id or '（无簇号）'}",
                   cluster_id=cluster_id, matched=matched_refs)


def judge_batch(cases: Sequence[Mapping[str, Any]]) -> List[Judgement]:
    """批量判定金标准夹具（cases.jsonl 的一行一例）。"""
    judgements: List[Judgement] = []
    for case in cases:
        case_id = str(case.get("case_id", f"case-{len(judgements) + 1}"))
        input_payload = case.get("input") or {}
        judgements.append(
            judge_case(case_id, input_payload.get("current") or {}, input_payload.get("priors") or [])
        )
    return judgements


# ============================================================ 候选簇置信度排序与阈值（任务 25）

@dataclass(frozen=True)
class ThresholdEntry:
    """阈值/权重登记条目：改动必须留痕（依据文件 + 文号 + 条款 + 阈值 + 生效日期 + 理由）。"""

    key: str
    value: str
    effective_date: str
    basis: str
    reason: str


@dataclass(frozen=True)
class ConfidenceWeights:
    """置信度构成权重（写进配置而非硬编码；改动须登记 THRESHOLD_REGISTRY）。"""

    lexical: float = 0.35   # 词法基线分（句式模板族/别名/摘要/接口/时间特征）
    model: float = 0.30     # 模型置信度（抽取/归并模型给出的 confidence）
    entity: float = 0.20    # 实体一致度（接口码 + 调用方 + 报文形状）
    digest: float = 0.15    # 摘要一致度（报文摘要相同是最强复发信号）

    def as_dict(self) -> Dict[str, float]:
        return {"lexical": self.lexical, "model": self.model,
                "entity": self.entity, "digest": self.digest}


#: 缺省权重（2026-12-21 起生效；依据与理由见 THRESHOLD_REGISTRY）。
CONFIDENCE_WEIGHTS = ConfidenceWeights()

#: 自动归并置信度阈值：≥ 阈值才自动合并；低于阈值标「需人工裁定」。
CONFIDENCE_MERGE_THRESHOLD = 0.60

#: 阈值登记表（任务 25）：任何阈值/权重改动都必须在这里加一行留痕。
THRESHOLD_REGISTRY: Tuple[ThresholdEntry, ...] = (
    ThresholdEntry(
        key="confidence.weights",
        value="lexical=0.35, model=0.30, entity=0.20, digest=0.15",
        effective_date="2026-12-21",
        basis="spec.md §7 模型边界（确定性基线覆盖约一半场景，模型为增强层）；金标准 60 例行为约束",
        reason="词法基线是模型不可达时的兜底路径，权重最高；模型置信度次之；实体/摘要一致度作辅助信号",
    ),
    ThresholdEntry(
        key="confidence.merge_threshold",
        value="0.60",
        effective_date="2026-12-21",
        basis="与词法归并阈值（lexical.MERGE_THRESHOLD=0.6）同口径；金标准 P/N 族拆分行为约束",
        reason="低于阈值的簇不自动合并、一律交人工裁定——跨措辞归并存在语义歧义，人工闸门是设计的一部分（R5）",
    ),
    ThresholdEntry(
        key="lexical.weights",
        value="template_family=0.5, alias_hit=0.3, digest_strong=0.9, interface=0.1, temporal=0.1",
        effective_date="2026-12-21",
        basis="source 产品 mem0 多路融合阈值纪律（threshold 先于 score blending，github_ref 摘录）；院内错误文案脱敏抽样",
        reason="摘要相同是最强复发信号给 0.9；模板族/别名命中是可解释的主力信号；接口/时间特征只作弱加分防止跨接口误并",
    ),
    ThresholdEntry(
        key="bm25.normalization",
        value="relevance=-bm25; quantile_low=0.05; quantile_high=0.95; degenerate: all-equal>0→1.0, all-zero→0.0; single-hit→1.0",
        effective_date="2026-12-21",
        basis="源产品 BM25 折算到 0–1 再参与融合的口径（github_ref 摘录）；SQLite FTS5 bm25() 越小越相关的排序值约定",
        reason="分位截断防离群分压扁主体；全同分/全零/单条命中的边界行为写死，杜绝除零与「算不出被当成不相关」",
    ),
    ThresholdEntry(
        key="entity.weighting",
        value="interface_code=0.5, caller_system=0.3, payload_shape=0.2, batch_date=0.05; min_weight=0.1; cap=0.5",
        effective_date="2026-12-21",
        basis="源产品实体加权上限纪律（entities linked across memories for retrieval boosting，github_ref 摘录）；权威实体＝接口码+报文摘要（spec.md §4.1）",
        reason="接口码是权威实体成分权重最高；批次日期是弱实体（0.05 < 阈值 0.1）命中不参与加权；总加权上限 0.5 防止实体命中压过语义把不相关事实拉上来",
    ),
    ThresholdEntry(
        key="fusion.formula",
        value="combined=min((semantic+bm25+entity)/2.5, 1.0); semantic_gate=0.3; lexical_only_branch=(bm25+entity)/1.5",
        effective_date="2026-12-21",
        basis="源产品 score_and_rank 融合公式与「threshold 先于 score blending」纪律（github_ref/mem0/skills/mem0/SKILL.md:142 摘录）；max_possible 按三路上限（语义 1.0 + BM25 1.0 + 实体 0.5）计算",
        reason="语义分低于 0.3 直接淘汰不进融合（顺序反了会拉出不相关事实）；语义不可用走纯词法+实体分支并标注「本次未用语义」，不可用不按 0 分参与融合",
    ),
    ThresholdEntry(
        key="recency.decay",
        value="weight=floor+(1-floor)*0.5^(age_days/half_life); half_life_days=30.0; floor=0.2",
        effective_date="2026-12-21",
        basis="院内实务：三个月前的处置结论不如上周的适用（task.json id 58）；指数衰减是时间感知检索的通用口径",
        reason="半衰期 30 天让月内事实保持高权重、季度事实衰减到地板；地板 0.2 保证很旧的事实仍有基础适用度不清零；衰减只作用于排序分，依据卡展示时间不改动；时间缺失按地板值保守计",
    ),
)


@dataclass
class RankedCluster:
    """排序后的候选簇：置信度 + 构成明细 + 是否自动归并。"""

    cluster_id: str
    confidence: float
    breakdown: Dict[str, float]
    auto_merge: bool
    needs_human: bool
    representative_event_time: str = ""
    member_count: int = 0
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "confidence": round(self.confidence, 4),
            "breakdown": {k: round(v, 4) for k, v in self.breakdown.items()},
            "auto_merge": self.auto_merge,
            "needs_human": self.needs_human,
            "representative_event_time": self.representative_event_time,
            "member_count": self.member_count,
            "note": self.note,
        }


def compute_confidence(
    breakdown: Mapping[str, float],
    weights: ConfidenceWeights = CONFIDENCE_WEIGHTS,
) -> float:
    """置信度 = Σ(分量 × 权重)。缺分量按 0 计，不自动补造。"""
    total = 0.0
    for name, weight in weights.as_dict().items():
        value = breakdown.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total += float(value) * weight
    return total


def rank_clusters(
    candidates: Sequence[Mapping[str, Any]],
    *,
    threshold: float = CONFIDENCE_MERGE_THRESHOLD,
    weights: ConfidenceWeights = CONFIDENCE_WEIGHTS,
) -> List[RankedCluster]:
    """候选簇置信度排序与阈值过滤。

    输入每条候选至少含：``cluster_id``、``breakdown``（lexical/model/entity/digest
    各 0–1 分量）、``representative_event_time``（代表文案的事件时间）、
    ``member_count``、``note``（可选）。

    排序口径：置信度降序 → 同分按事件时间倒序（新簇在前）→ 簇号升序（稳定）。
    阈值口径：``confidence >= threshold`` 自动归并（含等号，行为明确）；
    低于阈值不自动合并，标「需人工裁定」。
    """
    ranked: List[RankedCluster] = []
    for candidate in candidates:
        breakdown = dict(candidate.get("breakdown") or {})
        confidence = compute_confidence(breakdown, weights)
        auto_merge = confidence >= threshold
        ranked.append(
            RankedCluster(
                cluster_id=str(candidate.get("cluster_id", "")),
                confidence=confidence,
                breakdown=breakdown,
                auto_merge=auto_merge,
                needs_human=not auto_merge,
                representative_event_time=str(candidate.get("representative_event_time", "")),
                member_count=int(candidate.get("member_count", 0)),
                note=str(candidate.get("note", "")),
            )
        )
    # 排序口径（分趟稳定排序实现）：置信度降序 → 同分按事件时间倒序（新簇在前）
    # → 簇号升序（完全确定，测试可复现）。
    ranked.sort(key=lambda r: r.cluster_id)
    ranked.sort(key=lambda r: r.representative_event_time, reverse=True)
    ranked.sort(key=lambda r: -r.confidence)
    return ranked


def threshold_registry_text() -> str:
    """阈值登记表的可读文本（落产物与界面留痕用）。"""
    lines: List[str] = []
    for entry in THRESHOLD_REGISTRY:
        lines.append(
            f"[{entry.effective_date}] {entry.key} = {entry.value}\n"
            f"  依据：{entry.basis}\n  理由：{entry.reason}"
        )
    return "\n".join(lines)
