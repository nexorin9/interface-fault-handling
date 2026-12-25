"""抽取输出 schema 与结构化解析（JSON Schema 强约束 + 证据 span 回指）。

模型只出候选簇与依据引用，输出必须受 JSON Schema 强约束：**不合规输出不得当成
事实入库**。本模块是网关（任务 8）之后的解析层：

1. **schema 校验**：复用 ``gateway.model.FACTS_SCHEMA``（必填六字段、类型写死）；
   校验失败由调用方（任务 9 主路径）重试 1 次，仍失败走降级并把原因落操作账；
2. **类型收敛**：confidence 收敛到 0–1（越界截断，不丢弃整条）；缺字段填 null
   不编造——模型没给出的信息一律留空，绝不替它补；
3. **证据 span 回指**：``evidence_span`` 必须能在对应原始 ``error_text`` 里定位到
   （字符起止偏移，0 ≤ start < end ≤ len(text)）；定位不到即判该条**不可用**
   （计入 unusable_count 并给原因），而不是照单收下——依据卡每条结论都要能点回
   原始记录（R1），回指不了的结论等于没有依据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ifh.gateway.model import FACTS_SCHEMA

#: 解析态（与 models.ParseStatus 同口径，这里单列避免循环依赖）。
PARSE_OK = "可解析"
PARSE_UNUSABLE = "不可用"


@dataclass(frozen=True)
class ParsedFact:
    """一条解析并收敛后的候选事实。"""

    interface_code: str
    normalized_error_code: Optional[str]
    root_cause: Optional[str]
    summary: Optional[str]
    evidence_span: Optional[Tuple[int, int]]
    confidence: Optional[float]
    usable: bool
    unusable_reason: str = ""
    source_event_index: int = -1

    def to_dict(self) -> Dict[str, Any]:
        return {
            "interface_code": self.interface_code,
            "normalized_error_code": self.normalized_error_code,
            "root_cause": self.root_cause,
            "summary": self.summary,
            "evidence_span": list(self.evidence_span) if self.evidence_span else None,
            "confidence": self.confidence,
            "usable": self.usable,
            "unusable_reason": self.unusable_reason,
            "source_event_index": self.source_event_index,
        }


@dataclass
class ParseOutcome:
    """一次抽取输出解析的完整结果。"""

    facts: List[ParsedFact] = field(default_factory=list)
    schema_error: str = ""
    schema_valid: bool = True

    @property
    def usable_facts(self) -> List[ParsedFact]:
        return [f for f in self.facts if f.usable]

    @property
    def unusable_count(self) -> int:
        return sum(1 for f in self.facts if not f.usable)

    def summary(self) -> Dict[str, Any]:
        return {
            "schema_valid": self.schema_valid,
            "schema_error": self.schema_error,
            "fact_count": len(self.facts),
            "usable": len(self.usable_facts),
            "unusable": self.unusable_count,
        }


def validate_payload(payload: Any) -> Tuple[List[Dict[str, Any]], str]:
    """JSON Schema 校验；返回 (facts 列表, 校验错误说明)。错误说明为空 = 通过。"""
    import jsonschema

    if not isinstance(payload, dict):
        return [], f"输出顶层不是对象：{type(payload).__name__}"
    try:
        jsonschema.validate(instance=payload, schema=FACTS_SCHEMA)
    except jsonschema.ValidationError as exc:
        return [], f"schema 校验失败：{exc.message}（路径：{'/'.join(str(p) for p in exc.absolute_path) or '根'}）"
    except jsonschema.SchemaError as exc:  # pragma: no cover
        return [], f"schema 配置错误：{exc.message}"
    return list(payload.get("facts") or []), ""


def _converge_confidence(value: Any) -> Optional[float]:
    """confidence 收敛到 0–1：数字截断；非数字填 null（不编造）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0.0, min(1.0, float(value)))
    return None


def _or_none(value: Any) -> Optional[str]:
    """字符串字段收敛：缺失/空 → None（不编造）。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _locate_span(
    fact_interface: str,
    span_raw: Any,
    events: Sequence[Mapping[str, Any]],
) -> Tuple[Optional[Tuple[int, int]], int, str]:
    """证据 span 回指：在对应原始 error_text 里定位字符起止偏移。

    返回 (span 或 None, 命中的源事件下标, 不可用原因)。
    """
    if not isinstance(span_raw, Mapping):
        return None, -1, "evidence_span 缺失或不是对象"
    start = span_raw.get("start")
    end = span_raw.get("end")
    if not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool) or isinstance(end, bool):
        return None, -1, "evidence_span 起止不是整数"

    candidates = [
        (i, str(e.get("error_text") or ""))
        for i, e in enumerate(events)
        if (e.get("interface_code") or "") == fact_interface
    ]
    if not candidates:
        return None, -1, f"interface_code {fact_interface!r} 未匹配到任何源事件，span 无处回指"
    for index, text in candidates:
        if 0 <= start < end <= len(text):
            return (start, end), index, ""
    return None, candidates[0][0], (
        f"evidence_span [{start}, {end}) 在原始 error_text 中定位不到"
        f"（候选文本长度 {[len(t) for _, t in candidates]}）"
    )


def converge_fact(raw: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> ParsedFact:
    """单条事实的类型收敛 + span 回指；不可用条目标原因不丢弃。"""
    interface_code = _or_none(raw.get("interface_code")) or ""
    span, source_index, span_reason = _locate_span(interface_code, raw.get("evidence_span"), events)
    confidence = _converge_confidence(raw.get("confidence"))

    usable = not span_reason
    reason = "" if usable else span_reason
    return ParsedFact(
        interface_code=interface_code,
        normalized_error_code=_or_none(raw.get("normalized_error_code")),
        root_cause=_or_none(raw.get("root_cause")),
        summary=_or_none(raw.get("summary")),
        evidence_span=span,
        confidence=confidence,
        usable=usable,
        unusable_reason=reason,
        source_event_index=source_index,
    )


def parse_extraction(payload: Any, *, events: Sequence[Mapping[str, Any]]) -> ParseOutcome:
    """解析一次抽取输出：先 schema 校验，再逐条收敛与 span 回指。

    schema 不通过 → 返回带 ``schema_error`` 的空结果（调用方重试 1 次，仍失败
    走降级并把原因落操作账）；通过 → 逐条解析，span 定位不到的条目标不可用。
    """
    facts_raw, schema_error = validate_payload(payload)
    outcome = ParseOutcome(facts=[], schema_error=schema_error, schema_valid=not schema_error)
    if schema_error:
        return outcome
    for raw in facts_raw:
        outcome.facts.append(converge_fact(raw, events))
    return outcome