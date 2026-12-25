"""单遍抽取与跨措辞根因归并主路径（核心 M3）：候选簇 + 人工推翻回流。

主路径（task.json id 9）：

    错误文案 → 清洗（clean）→ 单遍抽取结构化事实（确定性抽取；模型可用时
    叠加 ModelGateway 抽取）→ 词法基线归并（lexical）→ 模型增强归并
    （root_cause 分组）→ 候选簇 + 依据引用 → **只进「待确认」**。

硬纪律：

- 候选簇**永不自动写回、永不自动推进状态**——人工逐簇勾选或推翻（任务 11/26
  承接写回与推翻；本模块不 import 任何写回组件）；
- 模型不可达 → 词法基线仍出候选簇，``degraded=True`` + ``model_used=False``
  标注「本次未用模型」（写回按钮禁用由 UI 层按 degraded 标记接线，任务 48–52）；
- R5「跨措辞同一根因归并」是**经验推断项**（院内无对应官方条款）：所有跨措辞
  归并候选都进 ``r5_pending`` 待确认清单，与 R1–R4 / R6 / R8 的硬规则分开，
  由人工逐簇确认后才成为先例（写入 cluster_id→root_cause 映射）。

置信度构成接任务 25 的权重登记：lexical（模板族纯度）/ model（模型根因分组
贡献）/ entity（接口码一致度）/ digest（摘要一致度），``rank_clusters`` 排序。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ifh.engine.clean import CleanResult, clean_error_text
from ifh.engine.cluster import (
    CONFIDENCE_MERGE_THRESHOLD,
    RankedCluster,
    compute_confidence,
)
from ifh.engine.extract import parse_extraction
from ifh.engine.lexical import (
    LexicalFeature,
    extract_features,
    lexical_merge,
    pair_score,
)
from ifh.engine.normalize import (
    degraded_digest,
    normalize_error_code,
    payload_digest,
    payload_shape,
)

_CST = timezone(timedelta(hours=8))

#: 候选簇状态：只进「待确认」，人工逐簇勾选或推翻（本模块不推进状态）。
STATE_PENDING_CONFIRM = "待确认"

#: R5 待确认清单的固定说明（经验推断项，与硬规则分开）。
R5_PENDING_NOTE = (
    "R5 跨措辞同一根因归并为经验推断项（院内无对应官方条款）：候选簇由词法基线/模型产生，"
    "全部须人工逐簇确认后才写入 cluster_id→root_cause 映射成为新先例；"
    "与 R1–R4 / R6 / R8 的硬规则分开，不作为自动判定依据。"
)


@dataclass
class ExtractedFact:
    """单遍抽取产出的一条结构化故障事实（确定性口径）。"""

    fact_ref: str
    source_event_index: int
    interface_code: str
    raw_error_code: str
    normalized_error_code: str
    normalize_status: str
    error_text: str
    cleaned_text: str
    payload_digest: str
    payload_shape: str
    digest_missing: bool
    source_ref: str
    source_line: int
    evidence_span: Optional[Tuple[int, int]] = None
    model_root_cause: str = ""
    clean: Optional[CleanResult] = None

    def to_lexical_input(self) -> Dict[str, Any]:
        return {
            "interface_code": self.interface_code,
            "raw_error_code": self.raw_error_code,
            "error_text": self.cleaned_text or self.error_text,
            "payload_digest": self.payload_digest,
        }


@dataclass
class EvidenceRef:
    """候选簇的一条依据引用：点回原始记录（R1）。"""

    fact_ref: str
    source_ref: str
    source_line: int
    span: Optional[Tuple[int, int]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fact_ref": self.fact_ref,
            "source_ref": self.source_ref,
            "source_line": self.source_line,
            "span": list(self.span) if self.span else None,
        }


@dataclass
class CandidateCluster:
    """候选簇：接口岗在窗口里逐簇勾选/推翻的对象（不自动写回）。"""

    cluster_id: str
    representative_text: str
    root_cause_draft: str
    member_fact_refs: List[str]
    evidence_refs: List[EvidenceRef]
    confidence: float
    confidence_breakdown: Dict[str, float]
    model_used: bool
    merge_basis: str
    state: str = STATE_PENDING_CONFIRM
    needs_human: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "representative_text": self.representative_text,
            "root_cause_draft": self.root_cause_draft,
            "member_fact_refs": list(self.member_fact_refs),
            "evidence_refs": [ref.to_dict() for ref in self.evidence_refs],
            "confidence": round(self.confidence, 4),
            "confidence_breakdown": {k: round(v, 4) for k, v in self.confidence_breakdown.items()},
            "model_used": self.model_used,
            "merge_basis": self.merge_basis,
            "state": self.state,
            "needs_human": self.needs_human,
        }


@dataclass
class R5PendingItem:
    """R5 待确认清单条目（经验推断项，人工确认前不作数）。"""

    cluster_id: str
    member_fact_refs: List[str]
    merge_basis: str
    note: str = R5_PENDING_NOTE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "member_fact_refs": list(self.member_fact_refs),
            "merge_basis": self.merge_basis,
            "note": self.note,
        }


@dataclass
class MergePipelineResult:
    """主路径运行结果。"""

    clusters: List[CandidateCluster] = field(default_factory=list)
    facts: List[ExtractedFact] = field(default_factory=list)
    failures: List[Dict[str, Any]] = field(default_factory=list)
    r5_pending: List[R5PendingItem] = field(default_factory=list)
    degraded: bool = False
    model_used: bool = False
    model_error_code: str = ""
    generated_at: str = field(default_factory=lambda: datetime.now(_CST).isoformat())

    def summary(self) -> Dict[str, Any]:
        return {
            "fact_count": len(self.facts),
            "cluster_count": len(self.clusters),
            "failures": len(self.failures),
            "r5_pending_count": len(self.r5_pending),
            "degraded": self.degraded,
            "model_used": self.model_used,
            "model_error_code": self.model_error_code,
            "states": sorted({c.state for c in self.clusters}),
        }


class _UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def extract_single_pass(
    events: Sequence[Mapping[str, Any]],
) -> Tuple[List[ExtractedFact], List[Dict[str, Any]]]:
    """单遍抽取：错误文案 → 清洗 → 结构化事实。

    脏文案（不可解析）进 failures 清单，不阻断其余事件（与取数层同口径）。
    """
    facts: List[ExtractedFact] = []
    failures: List[Dict[str, Any]] = []
    for index, event in enumerate(events):
        source_ref = str(event.get("source_ref") or f"event-{index + 1}")
        source_line = int(event.get("source_line") or index + 1)
        raw_text = event.get("error_text") or ""
        clean = clean_error_text(raw_text if isinstance(raw_text, str) else bytes(raw_text))
        if clean.unparseable:
            failures.append({
                "fact_index": index,
                "error_code": clean.failure_code,
                "message": clean.failure_message,
                "source_ref": source_ref,
                "source_line": source_line,
            })
            continue

        text_for_norm = clean.normalized_text or str(raw_text)
        raw_code = str(event.get("raw_error_code") or "")
        normalized = normalize_error_code(raw_code, text_for_norm)
        payload = str(event.get("payload") or "")
        digest = payload_digest(payload)
        digest_missing = not digest
        if digest_missing:
            digest = degraded_digest(
                str(event.get("interface_code") or ""), raw_code, text_for_norm,
            )
        shape = payload_shape(payload) if payload else ""

        # 依据引用 span：清洗层片段偏移里取第一个异常标记/应用帧（可回指原文）
        span: Optional[Tuple[int, int]] = None
        for fragment in clean.fragments:
            span = (fragment.start, fragment.end)
            break

        facts.append(
            ExtractedFact(
                fact_ref=f"evt-{index + 1}",
                source_event_index=index,
                interface_code=str(event.get("interface_code") or ""),
                raw_error_code=raw_code,
                normalized_error_code=normalized.normalized_error_code,
                normalize_status=normalized.status,
                error_text=str(raw_text),
                cleaned_text=text_for_norm,
                payload_digest=digest,
                payload_shape=shape,
                digest_missing=digest_missing,
                source_ref=source_ref,
                source_line=source_line,
                evidence_span=span,
                clean=clean,
            ),
        )
    return facts, failures


def _model_root_cause_groups(
    facts: Sequence[ExtractedFact],
    gateway: Any,
    events: Sequence[Mapping[str, Any]],
) -> Tuple[Dict[str, List[int]], bool, str]:
    """模型增强归并：ModelGateway 抽取的 root_cause 分组。

    返回 (root_cause 标准串 → 事件下标列表, model_used, error_code)。
    模型不可达/输出不合规 → ({}, False, error_code)，词法基线照常出簇。
    """
    if gateway is None:
        return {}, False, ""
    call = gateway.extract_facts([dict(event) for event in events])
    if not call.ok:
        return {}, False, call.error_code
    outcome = parse_extraction({"facts": call.facts}, events=list(events))
    groups: Dict[str, List[int]] = {}
    for parsed in outcome.usable_facts:
        root_cause = (parsed.root_cause or "").strip()
        if not root_cause:
            continue
        key = " ".join(root_cause.split()).casefold()
        event_index = parsed.source_event_index
        if event_index >= 0:
            groups.setdefault(key, []).append(event_index)
    return groups, True, ""


def run_merge_pipeline(
    events: Sequence[Mapping[str, Any]],
    *,
    gateway: Any = None,
    threshold: float = CONFIDENCE_MERGE_THRESHOLD,
) -> MergePipelineResult:
    """主路径：清洗 → 单遍抽取 → 词法归并 → 模型增强归并 → 候选簇 + 依据引用。"""
    result = MergePipelineResult()
    facts, failures = extract_single_pass(events)
    result.facts = facts
    result.failures = failures

    if not facts:
        result.degraded = True
        result.model_error_code = result.model_error_code or "NO_PARSED_FACTS"
        return result

    # 词法基线归并（模型不可达时归并不停摆）
    lex_clusters = lexical_merge([fact.to_lexical_input() for fact in facts])
    union = _UnionFind(len(facts))
    merge_basis: Dict[int, str] = {}
    for cluster in lex_clusters:
        members = cluster.member_indices
        for other in members[1:]:
            union.union(members[0], other)
        if len(members) > 1:
            merge_basis[members[0]] = f"词法模板族（{cluster.family}）"

    # 模型增强归并：同 root_cause 的事件并入同簇
    root_groups, model_used, model_error = _model_root_cause_groups(facts, gateway, events)
    result.model_used = model_used
    result.degraded = not model_used
    if model_error:
        result.model_error_code = model_error
    if model_used:
        for members in root_groups.values():
            if len(members) > 1:
                for other in members[1:]:
                    union.union(members[0], other)
                merge_basis.setdefault(members[0], "模型根因分组")

    # 组装候选簇
    groups: Dict[int, List[int]] = {}
    for index in range(len(facts)):
        groups.setdefault(union.find(index), []).append(index)

    features = [extract_features(fact.to_lexical_input(), i) for i, fact in enumerate(facts)]
    candidates: List[CandidateCluster] = []
    for root, members in sorted(groups.items()):
        member_facts = [facts[i] for i in members]
        head = member_facts[0]
        cluster_id = f"cand-{root:03d}-{head.interface_code or 'mixed'}"

        # 依据引用：每条成员都带 (source_ref, source_line)（R1）
        evidence_refs = [
            EvidenceRef(fact_ref=fact.fact_ref, source_ref=fact.source_ref,
                        source_line=fact.source_line, span=fact.evidence_span)
            for fact in member_facts
        ]

        # 置信度构成（任务 25 权重）
        family_purity = _family_purity(features, members)
        digest_shared = len({f.payload_digest for f in member_facts if not f.digest_missing}) <= 1
        entity_shared = len({f.interface_code for f in member_facts}) == 1
        breakdown = {
            "lexical": family_purity,
            "model": 1.0 if _has_model_basis(merge_basis, members) else 0.0,
            "entity": 1.0 if entity_shared else 0.0,
            "digest": 1.0 if (digest_shared and not any(f.digest_missing for f in member_facts)) else 0.0,
        }
        confidence = compute_confidence(breakdown)

        basis = merge_basis.get(members[0], "") or ("单条事实，无归并" if len(members) == 1 else "词法模板族")
        needs_human = (
            len(members) > 1  # 一切跨措辞归并都须人工确认（R5 经验推断）
            or result.degraded
        )
        candidates.append(
            CandidateCluster(
                cluster_id=cluster_id,
                representative_text=head.cleaned_text or head.error_text,
                root_cause_draft=_root_cause_draft(head, root_groups, facts, members),
                member_fact_refs=[fact.fact_ref for fact in member_facts],
                evidence_refs=evidence_refs,
                confidence=confidence,
                confidence_breakdown=breakdown,
                model_used=model_used,
                merge_basis=basis,
                state=STATE_PENDING_CONFIRM,
                needs_human=needs_human,
            ),
        )

    candidates.sort(key=lambda c: (-c.confidence, c.cluster_id))
    result.clusters = candidates

    # R5 待确认清单：所有多成员归并簇（经验推断项，人工确认前不作数）
    for cluster in candidates:
        if len(cluster.member_fact_refs) > 1:
            result.r5_pending.append(
                R5PendingItem(
                    cluster_id=cluster.cluster_id,
                    member_fact_refs=cluster.member_fact_refs,
                    merge_basis=cluster.merge_basis,
                ),
            )
    return result


def _family_purity(features: Sequence[LexicalFeature], members: Sequence[int]) -> float:
    """模板族纯度：簇内成员共享主导模板族的比例（无族信息按 0.5 保守计）。"""
    if not members:
        return 0.0
    families = [features[i].family for i in members if features[i].family]
    if not families:
        return 0.5
    dominant = max(set(families), key=families.count)
    return families.count(dominant) / len(members)


def _has_model_basis(merge_basis: Mapping[int, str], members: Sequence[int]) -> bool:
    return any(merge_basis.get(i) == "模型根因分组" for i in members)


def _root_cause_draft(
    head: ExtractedFact,
    root_groups: Mapping[str, List[int]],
    facts: Sequence[ExtractedFact],
    members: Sequence[int],
) -> str:
    """根因描述草稿：模型 root_cause 优先，否则用标准化码族标签（人工可改，不自动签名）。"""
    for key, group_members in root_groups.items():
        if any(i in group_members for i in members):
            return f"模型根因草稿：{key}（人工可改）"
    code = head.normalized_error_code or "未分类"
    return f"确定性草稿：{code} 族（人工可改，不自动签名）"