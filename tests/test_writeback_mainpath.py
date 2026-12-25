"""任务 11：写回主路径测试。

断言组对齐 task.json id 11 的 steps：确认写回后事实库新增一条且可被检索命中；
未确认时出站调用计数为 0；另加回执入库、同键不两张单、无回执不假装登记、
请求体 11 字段规范、出站失败留痕。ITSM 客户端用契约替身（真实实现在任务 46）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ifh.engine.retrieve import search_facts
from ifh.engine.statemachine import StateMachine
from ifh.models import FactState, FaultFact
from ifh.storage.store import EvidenceStore
from ifh.writeback.idempotency import (
    ERR_FINGERPRINT_CONFLICT,
    ERR_KEY_IN_FLIGHT,
    IdempotencyStore,
    compute_fingerprint,
    compute_idempotency_key,
)
from ifh.writeback.mainpath import (
    ITSM_BODY_FIELDS,
    ERR_ACTOR_INVALID,
    ERR_NOT_CONFIRMED,
    ERR_NO_RECEIPT,
    ERR_OUTBOUND_FAILED,
    ERR_STATE_INVALID,
    PriorHandlingEntry,
    WritebackCoordinator,
    WritebackRequest,
)

AT = "2026-12-29T09:00:00+08:00"


class FakeItsmClient:
    """ITSM 契约替身：记录出站次数与请求体（仅测试数据层）。"""

    def __init__(self, receipt_id: str = "ITSM-EXAMPLE-9001", *, raises: Exception | None = None,
                 no_receipt: bool = False) -> None:
        self.calls = 0
        self.bodies: List[Dict[str, Any]] = []
        self.keys: List[str] = []
        self.receipt_id = receipt_id
        self.raises = raises
        self.no_receipt = no_receipt

    def create_incident(self, body: Dict[str, Any], idempotency_key: str) -> Dict[str, Any]:
        self.calls += 1
        self.bodies.append(body)
        self.keys.append(idempotency_key)
        if self.raises is not None:
            raise self.raises
        if self.no_receipt:
            return {"receipt_id": "", "status_code": 202, "error_code": "ITSM_NO_RECEIPT",
                    "message": "受理中未给回执"}
        return {"receipt_id": self.receipt_id, "status_code": 201, "error_code": "", "message": "ok"}


def _fact(fact_id: str = "f-pending", **overrides) -> FaultFact:
    base = dict(
        fact_id=fact_id,
        event_time="2026-12-28T08:00:00+08:00",
        ingest_time="2026-12-28T08:05:00+08:00",
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text="调用订单提交接口时数据库连接超时",
        payload_digest="c84a17dd8006be99",
        payload_shape="order_type",
        source_ref="drop.csv",
        source_line=2,
        batch_date="2026-12-28",
        source_kind="file_drop",
        state=FactState.PENDING_CONFIRM.value,
        summary="数据库连接超时",
        handled_by="E1001",
    )
    base.update(overrides)
    return FaultFact(**base)


def _request(**overrides) -> WritebackRequest:
    base = dict(
        cluster_id="cand-000-HIS-ORDER-SUBMIT",
        interface_code="HIS-ORDER-SUBMIT",
        normalized_error_code="CONN_TIMEOUT",
        payload_digest="c84a17dd8006be99",
        batch_date="2026-12-28",
        first_seen_at="2026-12-28T08:00:00+08:00",
        last_seen_at="2026-12-29T08:00:00+08:00",
        recurrence_count=2,
        checked_fact_ids=("f-pending",),
        prior_handling=(PriorHandlingEntry(
            fact_id="f-prior", source_ref="TK-EXAMPLE-0301", source_line=7,
            handled_by="E2002", occurred_at="2026-11-01T08:00:00+08:00",
        ),),
        resolution_draft="补了中间件到 HIS 的网络白名单后解决",
        submitted_by="E1001",
        actor="E1001",
        current_state=FactState.PENDING_CONFIRM.value,
    )
    base.update(overrides)
    return WritebackRequest(**base)


@pytest.fixture()
def env(tmp_path: Path):
    store = EvidenceStore(tmp_path / "evidence.db")
    store.migrate()
    # 待确认事实先入库（写回前事实库里已有这条先例）
    store.insert_fact(_fact())
    idem = IdempotencyStore(store.connect())
    machine = StateMachine(store=store)
    client = FakeItsmClient()
    coordinator = WritebackCoordinator(store, idem, client, state_machine=machine)
    yield store, idem, machine, client, coordinator
    store.close()


# ---------------------------------------------------------------- 主路径成功


def test_confirmed_writeback_adds_searchable_fact(env):
    """确认写回后事实库新增一条处置事实，且立即可被下一次检索命中。"""
    store, _idem, _machine, client, coordinator = env
    facts = [_fact()]
    outcome = coordinator.confirm_and_writeback(_request(), facts=facts, at=AT)

    assert outcome.ok
    assert outcome.receipt_id == "ITSM-EXAMPLE-9001"
    assert client.calls == 1
    assert outcome.new_fact_id

    # 事实库新增一条（写回处置事实，带回执号与已登记状态）
    new_fact = store.get_fact(outcome.new_fact_id)
    assert new_fact is not None
    assert new_fact.receipt_id == "ITSM-EXAMPLE-9001"
    assert new_fact.state == FactState.REGISTERED.value
    assert new_fact.source_kind == "writeback"
    assert store.fact_count() == 2

    # 立即可被检索命中：同接口同码检索能召回这条先例
    hits = search_facts([*facts, new_fact], interface_code="HIS-ORDER-SUBMIT",
                        normalized_error_code="CONN_TIMEOUT", top_k=5)
    assert any(hit.fact.fact_id == outcome.new_fact_id for hit in hits)

    # 状态推进落操作账（待确认→已登记，持回执号）
    history = _machine.transition_history(outcome.new_fact_id)
    assert history and history[-1]["result"] == "成功"
    assert history[-1]["request"]["to_state"] == FactState.REGISTERED.value
    assert history[-1]["request"]["receipt_id"] == "ITSM-EXAMPLE-9001"

    # 写回动作落操作账
    ops = store.fetch_ops(object_id="cand-000-HIS-ORDER-SUBMIT")
    assert any(op["action"] == "writeback" and op["result"] == "成功" for op in ops)


def test_itsm_body_follows_spec_11_fields(env):
    """请求体字段严格按 spec.md §2.2：11 个字段齐全，prior_handling 带出处。"""
    _store, _idem, _machine, client, coordinator = env
    outcome = coordinator.confirm_and_writeback(
        _request(resolution_draft="联系 13812345678 核实后补白名单"),
        facts=[_fact()], at=AT,
    )
    assert outcome.ok
    body = client.bodies[0]
    assert set(body) == set(ITSM_BODY_FIELDS), "请求体必须恰为 §2.2 的 11 个字段"
    assert body["interface_code"] == "HIS-ORDER-SUBMIT"
    assert body["normalized_error_code"] == "CONN_TIMEOUT"
    assert body["payload_digest"] == "c84a17dd8006be99"
    assert body["recurrence_count"] == 2
    # prior_handling 每条带 fact_id/source_ref/source_line/handled_by/occurred_at
    prior = body["prior_handling"][0]
    assert set(prior) == {"fact_id", "source_ref", "source_line", "handled_by", "occurred_at"}
    # evidence_refs 带出处行号
    refs = body["evidence_refs"]
    assert refs and {"source_ref", "source_line"} <= set(refs[0])
    # resolution_draft 脱敏（手机号不落请求体）；submitted_by 工号占位
    assert "13812345678" not in body["resolution_draft"]
    assert body["submitted_by"] == "E1001"
    # 幂等键头与键一致
    assert client.keys[0] == compute_idempotency_key(
        "HIS-ORDER-SUBMIT", "CONN_TIMEOUT", "c84a17dd8006be99", "2026-12-28")


# ---------------------------------------------------------------- 零出站闸门


def test_unchecked_conclusions_zero_outbound(env):
    """未人工勾选时写回被拒，且出站调用计数为 0。"""
    _store, _idem, _machine, client, coordinator = env
    outcome = coordinator.confirm_and_writeback(
        _request(checked_fact_ids=()), facts=[_fact()], at=AT,
    )
    assert not outcome.ok
    assert outcome.error_code == ERR_NOT_CONFIRMED
    assert outcome.outbound_calls == 0
    assert client.calls == 0, "未确认时零出站调用"


def test_model_or_name_actor_zero_outbound(env):
    """模型/程序/姓名操作人一律拒：零出站（状态只由人工推进）。"""
    _store, _idem, _machine, client, coordinator = env
    for actor in ("", "model", "gateway-auto", "张三"):
        outcome = coordinator.confirm_and_writeback(
            _request(actor=actor), facts=[_fact()], at=AT,
        )
        assert not outcome.ok
        # 协调器闸门：非工号占位（含空/模型标识/姓名）一律 ERR_ACTOR_INVALID
        assert outcome.error_code == ERR_ACTOR_INVALID, actor
    assert client.calls == 0


def test_wrong_state_zero_outbound(env):
    """非「待确认」状态不得写回：零出站。"""
    _store, _idem, _machine, client, coordinator = env
    outcome = coordinator.confirm_and_writeback(
        _request(current_state=FactState.REGISTERED.value), facts=[_fact()], at=AT,
    )
    assert not outcome.ok
    assert outcome.error_code == ERR_STATE_INVALID
    assert client.calls == 0


def test_in_flight_key_zero_outbound(env):
    """幂等键在途：拒绝重复提交（409 语义），零出站。"""
    store, idem, _machine, client, coordinator = env
    key = compute_idempotency_key(
        "HIS-ORDER-SUBMIT", "CONN_TIMEOUT", "c84a17dd8006be99", "2026-12-28")
    body = _request().build_itsm_body({"f-pending": _fact()})
    idem.begin(key, compute_fingerprint(body), operator="E1001")  # 先占键（在途）

    outcome = coordinator.confirm_and_writeback(_request(), facts=[_fact()], at=AT)
    assert not outcome.ok
    assert outcome.error_code == ERR_KEY_IN_FLIGHT
    assert client.calls == 0


def test_same_key_replay_no_second_ticket(env):
    """同键重放：重放回执号，不再发第二张单（出站计数保持 1）。"""
    store, _idem, _machine, client, coordinator = env
    facts = [_fact()]
    first = coordinator.confirm_and_writeback(_request(), facts=facts, at=AT)
    assert first.ok and client.calls == 1

    # 同键同指纹再来一次 → 重放
    second = coordinator.confirm_and_writeback(_request(), facts=facts, at=AT)
    assert second.ok
    assert second.receipt_id == first.receipt_id
    assert client.calls == 1, "重放不得发第二张单"
    assert second.outbound_calls == 0
    assert store.fact_count() == 2, "重放不新增事实"


# ---------------------------------------------------------------- 失败语义


def test_no_receipt_does_not_fake_registration(env):
    """ITSM 未返回回执号：不得凭本地状态假装已登记（不臆造存储确认）。"""
    store, idem, _machine, client, coordinator = env
    client.no_receipt = True
    outcome = coordinator.confirm_and_writeback(_request(), facts=[_fact()], at=AT)
    assert not outcome.ok
    assert outcome.error_code == ERR_NO_RECEIPT
    assert client.calls == 1  # 出站了，但没回执
    assert store.fact_count() == 1, "无回执不新增处置事实"
    # 去重表落失败态（允许同键重试）
    key = compute_idempotency_key(
        "HIS-ORDER-SUBMIT", "CONN_TIMEOUT", "c84a17dd8006be99", "2026-12-28")
    assert idem.get(key)["state"] == "失败"
    assert idem.get(key)["error_code"] == "ITSM_NO_RECEIPT"


def test_outbound_failure_audited(env):
    """出站异常：落失败态 + 操作账失败动作，零新增事实。"""
    store, idem, _machine, client, coordinator = env
    client.raises = TimeoutError("ITSM connection timed out")
    outcome = coordinator.confirm_and_writeback(_request(), facts=[_fact()], at=AT)
    assert not outcome.ok
    assert outcome.error_code == ERR_OUTBOUND_FAILED
    assert store.fact_count() == 1
    ops = store.fetch_ops(object_id="cand-000-HIS-ORDER-SUBMIT")
    assert any(op["result"] == "失败" and op["error_code"] == ERR_OUTBOUND_FAILED for op in ops)
    key = compute_idempotency_key(
        "HIS-ORDER-SUBMIT", "CONN_TIMEOUT", "c84a17dd8006be99", "2026-12-28")
    assert idem.get(key)["state"] == "失败"


def test_rejection_is_audited(env):
    """拒绝写回也落操作账（失败动作可复核）。"""
    store, _idem, _machine, _client, coordinator = env
    coordinator.confirm_and_writeback(_request(checked_fact_ids=()), facts=[_fact()], at=AT)
    ops = store.fetch_ops(object_id="cand-000-HIS-ORDER-SUBMIT")
    assert ops and ops[0]["result"] == "失败"
    assert ops[0]["error_code"] == ERR_NOT_CONFIRMED