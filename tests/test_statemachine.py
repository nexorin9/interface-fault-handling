"""任务 44：状态机六态与非法迁移拒绝测试。

断言组对齐 task.json id 44 的 steps：合法迁移表逐条通过、非法迁移逐条被拒
并落操作账、缺字段不得闭环、中断后恢复不丢批次。
"""

from __future__ import annotations

from pathlib import Path
from typing import List

import pytest

from ifh.engine.statemachine import (
    ERR_INVALID_ACTOR,
    ERR_INVALID_TRANSITION,
    ERR_MISSING_CLOSURE_FIELDS,
    ERR_MODEL_AUTO_TRANSITION,
    LEGAL_TRANSITIONS,
    CollectorSession,
    StateMachine,
    TransitionRequest,
)
from ifh.models import CollectState, FactState
from ifh.storage.store import EvidenceStore

AT = "2026-12-27T09:00:00+08:00"


def _request(fact_id: str, from_state: str, to_state: str, **overrides) -> TransitionRequest:
    base = dict(fact_id=fact_id, from_state=from_state, to_state=to_state,
                actor="E1001", at=AT)
    base.update(overrides)
    return TransitionRequest(**base)


@pytest.fixture()
def store(tmp_path: Path) -> EvidenceStore:
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


# ---------------------------------------------------------------- 合法迁移表


def test_legal_transitions_pass_one_by_one():
    """合法迁移表逐条通过：采集→归簇→待确认→已登记→已闭环→被复用。"""
    machine = StateMachine()
    chain = [
        _request("f1", FactState.COLLECTED.value, FactState.CLUSTERED.value),
        _request("f1", FactState.CLUSTERED.value, FactState.PENDING_CONFIRM.value),
        _request("f1", FactState.PENDING_CONFIRM.value, FactState.REGISTERED.value,
                 receipt_id="ITSM-EXAMPLE-0001"),
        _request("f1", FactState.REGISTERED.value, FactState.CLOSED.value,
                 handled_by="E1001", confirmed_at=AT, receipt_id="ITSM-EXAMPLE-0001",
                 evidence_refs=(("drop.csv", 2),)),
        _request("f1", FactState.CLOSED.value, FactState.REUSED.value),
    ]
    for request in chain:
        ok, error_code, message = machine.validate(request)
        assert ok, f"{request.from_state}→{request.to_state} 应合法：{message}"
        assert error_code == ""
    # 合法迁移表覆盖六态
    assert set(LEGAL_TRANSITIONS) == set(FactState)
    assert LEGAL_TRANSITIONS[FactState.REUSED] == set(), "被复用是终态"


def test_transitions_audited_in_ops_ledger(store):
    """迁移落操作账：成功与拒绝都留痕，当前状态=最近成功迁移。"""
    machine = StateMachine(store=store)
    ok_result = machine.transition(
        _request("f1", FactState.COLLECTED.value, FactState.CLUSTERED.value),
    )
    assert ok_result.ok and ok_result.audited
    assert machine.current_state("f1") == FactState.CLUSTERED.value

    bad_result = machine.transition(
        _request("f1", FactState.COLLECTED.value, FactState.REGISTERED.value,
                 receipt_id="ITSM-X"),
    )
    assert not bad_result.ok and bad_result.audited
    assert bad_result.error_code == ERR_INVALID_TRANSITION
    # 拒绝不改状态
    assert machine.current_state("f1") == FactState.CLUSTERED.value

    history = machine.transition_history("f1")
    assert len(history) == 2
    assert {row["result"] for row in history} == {"成功", "拒绝"}
    ops = store.fetch_ops(object_id="f1")
    assert len(ops) == 2
    assert all(op["action"] == "state_transition" for op in ops)


# ---------------------------------------------------------------- 非法迁移


def test_illegal_transitions_rejected_one_by_one():
    """非法迁移逐条被拒：未确认直接已登记、已闭环后退回、跳级闭环、终态再迁。"""
    machine = StateMachine()
    illegal = [
        # 未确认直接到已登记（跳过 归簇/待确认/人工确认）
        (_request("f1", FactState.COLLECTED.value, FactState.REGISTERED.value,
                  receipt_id="ITSM-X"), ERR_INVALID_TRANSITION),
        # 已闭环后再退回待确认
        (_request("f1", FactState.CLOSED.value, FactState.PENDING_CONFIRM.value),
         ERR_INVALID_TRANSITION),
        # 待确认跳级到已闭环（缺 已登记 环节）
        (_request("f1", FactState.PENDING_CONFIRM.value, FactState.CLOSED.value,
                  handled_by="E1", confirmed_at=AT, receipt_id="R", evidence_refs=(("a", 1),)),
         ERR_INVALID_TRANSITION),
        # 终态再迁移
        (_request("f1", FactState.REUSED.value, FactState.CLOSED.value),
         ERR_INVALID_TRANSITION),
        # 逆向：已登记→归簇
        (_request("f1", FactState.REGISTERED.value, FactState.CLUSTERED.value),
         ERR_INVALID_TRANSITION),
    ]
    for request, expected_code in illegal:
        ok, error_code, message = machine.validate(request)
        assert not ok, f"{request.from_state}→{request.to_state} 应被拒"
        assert error_code == expected_code
        assert message


def test_unknown_state_rejected():
    """未知状态显式拒绝，不静默放行。"""
    machine = StateMachine()
    ok, error_code, _ = machine.validate(_request("f1", "采集", "不存在的状态"))
    assert not ok
    assert error_code == "UNKNOWN_STATE"


# ---------------------------------------------------------------- 模型不得自动推进


def test_model_auto_transition_rejected():
    """模型与程序都不得自动推进状态：无操作人/模型标识/非工号一律拒。"""
    machine = StateMachine()
    # 无操作人
    ok, error_code, _ = machine.validate(
        _request("f1", FactState.COLLECTED.value, FactState.CLUSTERED.value, actor=""),
    )
    assert not ok and error_code == ERR_MODEL_AUTO_TRANSITION
    # 模型标识
    for actor in ("model", "llm-gateway", "auto", "系统"):
        ok, error_code, message = machine.validate(
            _request("f1", FactState.COLLECTED.value, FactState.CLUSTERED.value, actor=actor),
        )
        assert not ok and error_code == ERR_MODEL_AUTO_TRANSITION, actor
    # 姓名拒收（只落工号）
    ok, error_code, _ = machine.validate(
        _request("f1", FactState.COLLECTED.value, FactState.CLUSTERED.value, actor="张三"),
    )
    assert not ok and error_code == ERR_INVALID_ACTOR


# ---------------------------------------------------------------- R3 缺字段不得闭环


def test_closure_requires_all_four_fields():
    """缺处置人/确认时间/回执号/依据出处任一项不得推进到已闭环（R3）。"""
    machine = StateMachine()
    full = dict(handled_by="E1001", confirmed_at=AT, receipt_id="ITSM-EXAMPLE-0002",
                evidence_refs=(("drop.csv", 2),))
    # 齐备 → 合法
    ok, _, _ = machine.validate(
        _request("f1", FactState.REGISTERED.value, FactState.CLOSED.value, **full),
    )
    assert ok
    # 四缺一 → 拒绝，且消息点名缺哪项
    missing_cases = [
        ("handled_by", {k: v for k, v in full.items() if k != "handled_by"}),
        ("confirmed_at", {k: v for k, v in full.items() if k != "confirmed_at"}),
        ("receipt_id", {k: v for k, v in full.items() if k != "receipt_id"}),
        ("evidence_refs", {k: v for k, v in full.items() if k != "evidence_refs"}),
    ]
    labels = {"handled_by": "处置人", "confirmed_at": "确认时间",
              "receipt_id": "回执号", "evidence_refs": "依据出处"}
    for field_name, kwargs in missing_cases:
        ok, error_code, message = machine.validate(
            _request("f1", FactState.REGISTERED.value, FactState.CLOSED.value, **kwargs),
        )
        assert not ok
        assert error_code == ERR_MISSING_CLOSURE_FIELDS
        assert labels[field_name] in message


def test_registered_requires_receipt():
    """已登记必须持回执号：写回成功拿回执号才算登记，不臆造存储确认。"""
    machine = StateMachine()
    ok, error_code, message = machine.validate(
        _request("f1", FactState.PENDING_CONFIRM.value, FactState.REGISTERED.value,
                 receipt_id=""),
    )
    assert not ok
    assert error_code == ERR_MISSING_CLOSURE_FIELDS
    assert "回执号" in message


# ---------------------------------------------------------------- 采集中断旁支


def test_interrupted_holds_pending_and_resume_does_not_lose():
    """采集中断：未处理流水挂起不丢；恢复后补处理；中断期间的事不追补。"""
    session = CollectorSession(batch_id="batch-001")
    session.hold({"file": "drop_a.csv", "rows": 5})
    session.hold({"file": "drop_b.csv", "rows": 3})
    assert session.pending_count == 2

    session.mark_interrupted("COLLECT_TIMEOUT 视图连接超时", at=AT)
    assert session.state == CollectState.INTERRUPTED.value
    assert session.pending_count == 2, "中断时挂起流水不丢"
    assert "采集中断" in session.status_line()

    resumed = session.resume(at="2026-12-27T10:00:00+08:00")
    assert resumed["resumed_pending"] == 2, "恢复后补处理挂起流水"
    assert {p["file"] for p in resumed["pending_payloads"]} == {"drop_a.csv", "drop_b.csv"}
    assert session.pending_count == 0
    assert "不追补" in resumed["note"]


def test_credential_failure_reports_invalid_not_no_history():
    """凭据失效报「凭据无效」而非「无历史」（R8）。"""
    session = CollectorSession(batch_id="batch-002")
    session.mark_interrupted("AUTH_INVALID_CREDENTIAL 凭据无效")
    assert session.interrupt_reason == "凭据无效"
    assert "凭据无效" in session.status_line()
    assert "无历史" not in session.status_line()


def test_not_collected_says_not_no_fault():
    """尚未采集态文案：没采到 ≠ 没发生。"""
    session = CollectorSession(batch_id="batch-003")
    assert session.state == CollectState.NOT_COLLECTED.value
    line = session.status_line()
    assert "尚未采集" in line
    assert "不代表没有故障发生" in line