"""实体绑定与归属歧义拒绝（权威实体＝接口码 + 报文摘要）。

权威实体是 ``interface_code`` + ``payload_digest``，**不是错误码**（spec.md §4.1）：

- 同一摘要命中多个接口码 → **拒绝合并**、标「归属歧义」、进待裁定队列交人工裁定；
- 摘要缺失 → 按退化键处理并标注摘要缺失，**禁止用空摘要把不同事实并成一条**；
- 错误码（``normalized_error_code``）只作归簇辅助键，不单独定簇——同码不同摘要
  是不同实体（同一接口同一类错的两次不同请求）。

这是「不静默改数据」的底线：归属拿不准的事实宁可挂起交人工，也不自动并簇。
人工裁定结果以追加记录留痕（只增不改，R7），原绑定关系可追溯。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ifh.engine.normalize import degraded_digest
from ifh.redaction import is_valid_staff_id, redact_text

_CST = timezone(timedelta(hours=8))


def _now() -> str:
    return datetime.now(_CST).isoformat()


@dataclass(frozen=True)
class EntityBinding:
    """一条事实的实体绑定结果。"""

    fact_ref: str            # 事实定位（fact_id 或 source_ref:source_line）
    interface_code: str
    payload_digest: str
    digest_missing: bool = False
    ambiguous: bool = False
    ambiguity_reason: str = ""
    degraded_key: str = ""   # 摘要缺失时的退化键（接口码+错误码+文案，口径稳定）
    resolved_interface: str = ""  # 人工裁定后的接口码（未裁定为空）

    @property
    def authoritative_key(self) -> Tuple[str, str]:
        """权威实体键：接口码 + 报文摘要（裁定后以裁定接口为准）。"""
        return (self.resolved_interface or self.interface_code, self.payload_digest)

    def to_dict(self) -> Dict[str, object]:
        return {
            "fact_ref": self.fact_ref,
            "interface_code": self.interface_code,
            "payload_digest": self.payload_digest,
            "digest_missing": self.digest_missing,
            "ambiguous": self.ambiguous,
            "ambiguity_reason": self.ambiguity_reason,
            "degraded_key": self.degraded_key,
            "resolved_interface": self.resolved_interface,
        }


@dataclass
class ArbitrationRecord:
    """一次人工裁定记录（只增不改，留痕）。"""

    arbitration_id: str
    fact_ref: str
    digest: str
    chosen_interface: str
    arbitrator: str
    reason: str
    created_at: str

    def to_dict(self) -> Dict[str, object]:
        return {
            "arbitration_id": self.arbitration_id,
            "fact_ref": self.fact_ref,
            "digest": self.digest,
            "chosen_interface": self.chosen_interface,
            "arbitrator": self.arbitrator,
            "reason": self.reason,
            "created_at": self.created_at,
        }


@dataclass
class EntityBindingResult:
    """一批事实的实体绑定结果。"""

    bindings: List[EntityBinding] = field(default_factory=list)
    arbitrations: List[ArbitrationRecord] = field(default_factory=list)

    @property
    def ambiguous_bindings(self) -> List[EntityBinding]:
        return [b for b in self.bindings if b.ambiguous and not b.resolved_interface]

    @property
    def pending_queue(self) -> List[Dict[str, object]]:
        """待裁定队列：按摘要聚合的歧义事实（交人工逐条裁定）。"""
        queue: Dict[str, Dict[str, object]] = {}
        for binding in self.ambiguous_bindings:
            entry = queue.setdefault(
                binding.payload_digest,
                {"digest": binding.payload_digest, "fact_refs": [], "interfaces": []},
            )
            entry["fact_refs"].append(binding.fact_ref)  # type: ignore[union-attr]
            if binding.interface_code not in entry["interfaces"]:  # type: ignore[union-attr]
                entry["interfaces"].append(binding.interface_code)  # type: ignore[union-attr]
        return list(queue.values())

    def binding_of(self, fact_ref: str) -> Optional[EntityBinding]:
        for binding in self.bindings:
            if binding.fact_ref == fact_ref:
                return binding
        return None

    def summary(self) -> Dict[str, int]:
        return {
            "total": len(self.bindings),
            "ambiguous": len(self.ambiguous_bindings),
            "digest_missing": sum(1 for b in self.bindings if b.digest_missing),
            "arbitrated": len(self.arbitrations),
        }


class EntityBindingError(ValueError):
    """实体绑定契约违反：裁定人工号非法、摘要与接口矛盾等。"""


def bind_entities(facts: Sequence[Mapping[str, object]]) -> EntityBindingResult:
    """对一批事实做实体绑定：权威键检查 + 歧义检测 + 摘要缺失退化。

    输入事实至少含：``fact_ref``（或 source_ref:source_line 兜底）、``interface_code``、
    ``payload_digest``、``raw_error_code``、``error_text``。
    """
    result = EntityBindingResult()

    # 第一遍：摘要 → 接口码集合（歧义检测的基础）
    digest_ifaces: Dict[str, Set[str]] = {}
    for fact in facts:
        digest = str(fact.get("payload_digest") or "")
        interface = str(fact.get("interface_code") or "")
        if digest:
            digest_ifaces.setdefault(digest, set()).add(interface)

    # 第二遍：逐条绑定
    for fact in facts:
        fact_ref = str(
            fact.get("fact_ref")
            or f"{fact.get('source_ref', '')}:{fact.get('source_line', '')}",
        )
        interface = str(fact.get("interface_code") or "")
        digest = str(fact.get("payload_digest") or "")
        digest_missing = not digest
        ambiguous = False
        reason = ""
        degraded_key = ""

        if digest_missing:
            # 摘要缺失：退化键＝接口码+错误码+错误文案（口径稳定），
            # 禁止用空摘要把不同事实并成一条
            degraded_key = degraded_digest(
                interface,
                str(fact.get("raw_error_code") or ""),
                str(fact.get("error_text") or ""),
            )
            reason = "摘要缺失，按退化键处理；不得用空摘要合并不同事实"
        elif len(digest_ifaces.get(digest, set())) > 1:
            # 同一摘要命中多个接口码 → 拒绝合并，标归属歧义
            ambiguous = True
            reason = (
                f"同一报文摘要命中多个接口码：{'、'.join(sorted(digest_ifaces[digest]))}，"
                "拒绝合并，进待裁定队列"
            )

        result.bindings.append(
            EntityBinding(
                fact_ref=fact_ref,
                interface_code=interface,
                payload_digest=digest,
                digest_missing=digest_missing,
                ambiguous=ambiguous,
                ambiguity_reason=reason,
                degraded_key=degraded_key,
            ),
        )
    return result


def arbitrate_ambiguity(
    result: EntityBindingResult,
    *,
    fact_ref: str,
    chosen_interface: str,
    arbitrator: str,
    reason: str = "",
    at: Optional[str] = None,
) -> ArbitrationRecord:
    """人工裁定归属歧义：选定接口码，追加裁定记录（原绑定关系保留可追溯）。"""
    if not is_valid_staff_id(arbitrator):
        raise EntityBindingError("裁定人必须是工号占位（只落工号不落姓名）")
    binding = result.binding_of(fact_ref)
    if binding is None:
        raise EntityBindingError(f"事实 {fact_ref} 不在绑定结果中")
    if not binding.ambiguous:
        raise EntityBindingError(f"事实 {fact_ref} 不是归属歧义绑定，无需裁定")
    if not chosen_interface:
        raise EntityBindingError("裁定必须选定接口码")

    record = ArbitrationRecord(
        arbitration_id="arb-" + hashlib.sha256(
            f"{fact_ref}|{chosen_interface}|{arbitrator}|{at or _now()}".encode("utf-8"),
        ).hexdigest()[:12],
        fact_ref=fact_ref,
        digest=binding.payload_digest,
        chosen_interface=chosen_interface,
        arbitrator=arbitrator.strip(),
        reason=redact_text(reason),
        created_at=at or _now(),
    )
    result.arbitrations.append(record)
    # 绑定对象是 frozen：用裁定后的新绑定替换（原记录仍在 arbitrations 留痕）
    result.bindings = [
        _replace(binding, resolved_interface=chosen_interface)
        if b.fact_ref == fact_ref else b
        for b in result.bindings
    ]
    return record


def _replace(binding: EntityBinding, *, resolved_interface: str) -> EntityBinding:
    return EntityBinding(
        fact_ref=binding.fact_ref,
        interface_code=binding.interface_code,
        payload_digest=binding.payload_digest,
        digest_missing=binding.digest_missing,
        ambiguous=binding.ambiguous,
        ambiguity_reason=binding.ambiguity_reason,
        degraded_key=binding.degraded_key,
        resolved_interface=resolved_interface,
    )