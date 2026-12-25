"""写回主路径：人工确认 → 幂等写回 ITSM → 回执入库 → 本次处置成为下一轮先例。

写回侧是本轮唯一真实改变院内业务状态的路径（spec.md §3/§4）：

- **人工逐条勾选**：未勾选时写回入口直接拒绝，**零出站调用**（断言守）；
- **幂等出站**：键 = sha256(接口码|错误码|摘要|批次日期)（任务 45），
  本地去重表先于出站；在途/异指纹/重放各有语义；
- **请求体字段按 spec.md §2.2 落盘**：title / interface_code /
  normalized_error_code / payload_digest / first_seen_at / last_seen_at /
  recurrence_count / prior_handling[] / evidence_refs[] / resolution_draft /
  submitted_by（11 个字段，任务 46 的真实客户端按此规范发）；
- **回执入库**：解析 receipt_id → 去重表完成态 → 以新事实追加进事实库
  （只增不改，R7）→ 状态推进「已登记(持回执号)」（任务 44 状态机校验，
  缺回执号不得推进）→ 该先例立即可被下一次检索命中；
- **模型与程序都不得自动写回**：协调器只接受带合法工号操作人的确认请求。

ITSM 客户端是注入的契约（``ItsmClient`` 协议）：真实 requests 实现在任务 46；
本主路径用契约测试（替身客户端）验证「未确认零出站」「同键不两张单」等行为。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

from ifh.engine.statemachine import (
    StateMachine,
    TransitionRequest,
    is_human_actor,
)
from ifh.models import FactState, FaultFact
from ifh.redaction import redact_text
from ifh.storage.store import EvidenceStore
from ifh.writeback.idempotency import (
    IdempotencyConflict,
    IdempotencyStore,
    compute_fingerprint,
    compute_idempotency_key,
)

_CST = timezone(timedelta(hours=8))

#: 稳定错误码（写回主路径）。
ERR_NOT_CONFIRMED = "WRITEBACK_NOT_CONFIRMED"
ERR_ACTOR_INVALID = "WRITEBACK_ACTOR_INVALID"
ERR_NO_RECEIPT = "WRITEBACK_NO_RECEIPT"
ERR_OUTBOUND_FAILED = "WRITEBACK_OUTBOUND_FAILED"
ERR_STATE_INVALID = "WRITEBACK_STATE_INVALID"

#: spec.md §2.2 请求体 11 字段（写死，任务 46 客户端按此发）。
ITSM_BODY_FIELDS: Tuple[str, ...] = (
    "title", "interface_code", "normalized_error_code", "payload_digest",
    "first_seen_at", "last_seen_at", "recurrence_count", "prior_handling",
    "evidence_refs", "resolution_draft", "submitted_by",
)


def _now() -> str:
    return datetime.now(_CST).isoformat()


@runtime_checkable
class ItsmClient(Protocol):
    """ITSM 出站客户端契约（任务 46 落地真实实现）。"""

    def create_incident(self, body: Dict[str, Any], idempotency_key: str) -> Dict[str, Any]:
        """写回一张故障单；返回 {"receipt_id": ..., "status_code": ..., "error_code": ..., "message": ...}。"""
        ...


@dataclass
class PriorHandlingEntry:
    """历史处置结论条目（ITSM body 的 prior_handling[]，每条带出处）。"""

    fact_id: str
    source_ref: str
    source_line: int
    handled_by: str
    occurred_at: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "source_ref": self.source_ref,
            "source_line": self.source_line,
            "handled_by": self.handled_by,
            "occurred_at": self.occurred_at,
        }


@dataclass
class WritebackRequest:
    """一次写回请求（人工勾选后的完整输入）。"""

    cluster_id: str
    interface_code: str
    normalized_error_code: str
    payload_digest: str
    batch_date: str
    first_seen_at: str = ""
    last_seen_at: str = ""
    recurrence_count: int = 1
    checked_fact_ids: Tuple[str, ...] = ()
    prior_handling: Tuple[PriorHandlingEntry, ...] = ()
    resolution_draft: str = ""
    submitted_by: str = ""
    actor: str = ""
    current_state: str = FactState.PENDING_CONFIRM.value

    def evidence_refs(self, facts_by_id: Dict[str, FaultFact]) -> List[Dict[str, Any]]:
        """依据出处：勾选事实的 (source_ref, source_line) 列表。"""
        refs: List[Dict[str, Any]] = []
        for fact_id in self.checked_fact_ids:
            fact = facts_by_id.get(fact_id)
            if fact is not None:
                refs.append({"source_ref": fact.source_ref, "source_line": fact.source_line})
        return refs

    def build_itsm_body(self, facts_by_id: Dict[str, FaultFact]) -> Dict[str, Any]:
        """按 spec.md §2.2 组装 11 字段请求体（resolution_draft 人工可改不自动签名）。"""
        title = f"{self.interface_code} {self.normalized_error_code}".strip()
        return {
            "title": title,
            "interface_code": self.interface_code,
            "normalized_error_code": self.normalized_error_code,
            "payload_digest": self.payload_digest,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "recurrence_count": int(self.recurrence_count),
            "prior_handling": [entry.to_dict() for entry in self.prior_handling],
            "evidence_refs": self.evidence_refs(facts_by_id),
            "resolution_draft": redact_text(self.resolution_draft),
            "submitted_by": self.submitted_by,
        }


@dataclass
class WritebackOutcome:
    """写回结果。"""

    ok: bool
    error_code: str = ""
    message: str = ""
    receipt_id: str = ""
    idempotency_key: str = ""
    new_fact_id: str = ""
    outbound_calls: int = 0
    body: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok, "error_code": self.error_code, "message": self.message,
            "receipt_id": self.receipt_id, "idempotency_key": self.idempotency_key,
            "new_fact_id": self.new_fact_id, "outbound_calls": self.outbound_calls,
        }


class WritebackCoordinator:
    """写回主路径协调器：人工确认 → 幂等出站 → 回执入库 → 先例可检索。"""

    def __init__(
        self,
        store: EvidenceStore,
        idempotency_store: IdempotencyStore,
        itsm_client: ItsmClient,
        state_machine: Optional[StateMachine] = None,
    ) -> None:
        self.store = store
        self.idempotency = idempotency_store
        self.itsm_client = itsm_client
        self.state_machine = state_machine or StateMachine(store=store)

    def confirm_and_writeback(
        self,
        request: WritebackRequest,
        *,
        facts: Sequence[FaultFact],
        at: Optional[str] = None,
    ) -> WritebackOutcome:
        """执行写回主路径。任何一步不合法都拒绝并落操作账，不静默改数据。"""
        facts_by_id = {fact.fact_id: fact for fact in facts}
        when = at or _now()

        # 1. 人工确认闸门：未勾选 → 拒绝，零出站
        if not request.checked_fact_ids:
            return self._reject(request, ERR_NOT_CONFIRMED,
                                "未人工勾选结论：写回按钮禁用口径，零出站调用", when)

        # 2. 操作人写死：模型与程序不得自动写回（模型标识/姓名/空一律拒）
        actor = (request.actor or "").strip()
        if not is_human_actor(actor):
            return self._reject(request, ERR_ACTOR_INVALID,
                                "写回必须由接口岗本人确认（工号占位，模型/程序/姓名一律拒）", when)

        # 3. 状态校验：只有「待确认」可以写回（非法迁移拒绝并落操作账）
        if request.current_state != FactState.PENDING_CONFIRM.value:
            return self._reject(
                request, ERR_STATE_INVALID,
                f"当前状态 {request.current_state} 不是「待确认」，不得写回", when,
            )

        # 4. 幂等键与占位（本地唯一约束先于出站）
        key = compute_idempotency_key(
            request.interface_code, request.normalized_error_code,
            request.payload_digest, request.batch_date,
        )
        body = request.build_itsm_body(facts_by_id)
        fingerprint = compute_fingerprint(body)
        try:
            begin = self.idempotency.begin(key, fingerprint, operator=actor)
        except IdempotencyConflict as exc:
            return self._reject(request, exc.error_code, exc.message, when, key=key)

        # 见键已完成：重放回执号，不再发第二张单（零出站）
        if begin.outcome == "replayed":
            return WritebackOutcome(
                ok=True, receipt_id=begin.receipt_id, idempotency_key=key,
                message=f"同键重放：重放回执号 {begin.receipt_id}，未发第二张单",
                outbound_calls=0, body=body,
            )

        # 5. 幂等出站（真实客户端任务 46；此处走注入契约）
        try:
            response = self.itsm_client.create_incident(body, key)
        except Exception as exc:
            self.idempotency.fail(key, ERR_OUTBOUND_FAILED)
            return self._reject(request, ERR_OUTBOUND_FAILED,
                                f"ITSM 出站失败：{exc}", when, key=key)

        receipt_id = str((response or {}).get("receipt_id") or "").strip()
        if not receipt_id:
            # 不臆造存储确认：拿不到回执号不算登记
            error_code = str((response or {}).get("error_code") or ERR_NO_RECEIPT)
            self.idempotency.fail(key, error_code)
            return self._reject(request, ERR_NO_RECEIPT,
                                f"ITSM 未返回回执号（{error_code}）：不得凭本地状态假装已登记", when, key=key)

        # 6. 回执入库：去重表完成态
        self.idempotency.complete(key, receipt_id)

        # 7. 以新事实追加进事实库（只增不改，R7），带 prior_handling 条目
        new_fact = self._append_handling_fact(request, facts_by_id, receipt_id, when)

        # 8. 状态推进「已登记(持回执号)」（状态机校验，缺回执号不得推进）
        transition = self.state_machine.transition(TransitionRequest(
            fact_id=new_fact.fact_id,
            from_state=FactState.PENDING_CONFIRM.value,
            to_state=FactState.REGISTERED.value,
            actor=actor,
            receipt_id=receipt_id,
            at=when,
        ))
        if not transition.ok:
            # 状态推进被拒是事故级信号：回执已入库但状态未推进，落操作账供复核
            self.store.log_writeback_op({
                "action": "state_transition_rollback_review",
                "object_type": "fact", "object_id": new_fact.fact_id,
                "result": "失败", "error_code": transition.error_code,
                "operator": actor, "detail": transition.message, "created_at": when,
            })

        # 9. 操作账留痕（写回动作）
        self.store.log_writeback_op({
            "action": "writeback",
            "object_type": "cluster", "object_id": request.cluster_id,
            "result": "成功", "error_code": "", "operator": actor,
            "idempotency_key": key, "duration_ms": 0, "attempts": 1,
            "detail": json.dumps({"receipt_id": receipt_id, "new_fact_id": new_fact.fact_id},
                                 ensure_ascii=False),
            "created_at": when,
        })

        return WritebackOutcome(
            ok=True, receipt_id=receipt_id, idempotency_key=key,
            new_fact_id=new_fact.fact_id, outbound_calls=1, body=body,
            message=f"写回成功：回执号 {receipt_id}，本次处置已入库成为下一轮先例",
        )

    # -- 内部 ---------------------------------------------------------------

    def _append_handling_fact(
        self,
        request: WritebackRequest,
        facts_by_id: Dict[str, FaultFact],
        receipt_id: str,
        when: str,
    ) -> FaultFact:
        """写回成功后的处置事实：带 prior_handling 条目，可被下一次检索命中。"""
        import hashlib

        seed = f"writeback|{request.cluster_id}|{receipt_id}|{when}"
        fact_id = "fact-wb-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        prior_summary = "；".join(
            f"{entry.fact_id}@{entry.source_ref}:{entry.source_line}"
            for entry in request.prior_handling
        )
        from dataclasses import replace

        fact = replace(
            next((f for f in facts_by_id.values() if f.fact_id == request.checked_fact_ids[0]), None)
            or FaultFact(
                fact_id=fact_id, event_time=when, ingest_time=when,
                interface_code=request.interface_code, caller_system="",
                raw_error_code="", normalized_error_code=request.normalized_error_code,
                error_text="", payload_digest=request.payload_digest, payload_shape="",
                source_ref=request.cluster_id, source_line=0, batch_date=request.batch_date,
                source_kind="writeback",
            ),
            fact_id=fact_id,
            event_time=when,
            ingest_time=when,
            interface_code=request.interface_code,
            normalized_error_code=request.normalized_error_code,
            payload_digest=request.payload_digest,
            batch_date=request.batch_date,
            source_ref=request.cluster_id,
            source_line=1,
            source_kind="writeback",
            state=FactState.REGISTERED.value,
            created_at=when,
            summary=redact_text(request.resolution_draft) or prior_summary or "写回处置事实",
            handled_by=request.submitted_by or request.actor,
            receipt_id=receipt_id,
            card_eligible=True,
        )
        self.store.insert_fact(fact)
        return fact

    def _reject(
        self,
        request: WritebackRequest,
        error_code: str,
        message: str,
        when: str,
        *,
        key: str = "",
    ) -> WritebackOutcome:
        """拒绝写回：落操作账（失败动作可复核），零出站。"""
        self.store.log_writeback_op({
            "action": "writeback",
            "object_type": "cluster", "object_id": request.cluster_id,
            "result": "失败", "error_code": error_code,
            "operator": request.actor, "idempotency_key": key,
            "detail": message, "created_at": when,
        })
        return WritebackOutcome(
            ok=False, error_code=error_code, message=message,
            idempotency_key=key, outbound_calls=0,
        )