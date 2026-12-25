"""任务 47：写回失败语义与退避重试测试。

断言组对齐 task.json id 47 的 steps：409 / 422 / 超时 / 部分成功四条路径各有
断言，重试次数不超过 2 且失败全部落操作账（错误码/请求 id/耗时/重试次数）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ifh.storage.store import EvidenceStore
from ifh.writeback.idempotency import (
    ERR_FINGERPRINT_CONFLICT,
    ERR_KEY_IN_FLIGHT,
    IdempotencyStore,
    compute_fingerprint,
)
from ifh.writeback.itsm_client import (
    ERR_409_IN_FLIGHT,
    ERR_CREDENTIAL_INVALID,
    ERR_TIMEOUT,
    ItsmClientError,
)
from ifh.writeback.retry import (
    IN_FLIGHT_RECHECK_LIMIT,
    MAX_RETRIES,
    WritebackBatchRunner,
    WritebackRetrier,
)

AT = "2026-12-30T09:00:00+08:00"
BODY = {"title": "t", "interface_code": "HIS", "recurrence_count": 1}
KEY = "idem-key-0001"


class ScriptedClient:
    """按预置次序返回响应或抛错的客户端替身（仅测试数据层）。"""

    def __init__(self, script: List[Any]) -> None:
        self.script = list(script)
        self.calls = 0
        self.bodies: List[Dict[str, Any]] = []
        self.keys: List[str] = []

    def create_incident(self, body: Dict[str, Any], idempotency_key: str) -> Dict[str, Any]:
        self.calls += 1
        self.bodies.append(body)
        self.keys.append(idempotency_key)
        if not self.script:
            raise AssertionError("ScriptedClient 脚本耗尽")
        nxt = self.script.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _timeout_error() -> ItsmClientError:
    return ItsmClientError(ERR_TIMEOUT, "ITSM 请求超时：connection timed out")


def _in_flight_error() -> ItsmClientError:
    return ItsmClientError(ERR_409_IN_FLIGHT, "ITSM 在途冲突（409）", status_code=409)


@pytest.fixture()
def env(tmp_path: Path):
    store = EvidenceStore(tmp_path / "evidence.db")
    store.migrate()
    idem = IdempotencyStore(store.connect())
    sleeps: List[float] = []
    yield store, idem, sleeps
    store.close()


# ---------------------------------------------------------------- 409 在途


def test_409_rechecks_same_key_not_second_ticket(env):
    """409 在途：等待后重查同键（同一幂等键重发），不是再发一张单。"""
    store, idem, sleeps = env
    client = ScriptedClient([
        _in_flight_error(),
        {"receipt_id": "ITSM-EXAMPLE-7001", "status_code": 201, "error_code": "", "message": "ok"},
    ])
    retrier = WritebackRetrier(client, idem, sleep=sleeps.append, in_flight_limit=IN_FLIGHT_RECHECK_LIMIT)
    attempt = retrier.writeback(BODY, KEY, operator="E1001")

    assert attempt.outcome == "成功"
    assert attempt.receipt_id == "ITSM-EXAMPLE-7001"
    assert attempt.attempts == 2
    # 两次出站用同一幂等键（重查而非新单）
    assert client.keys == [KEY, KEY]
    # 等待发生了（409 重查前的等待）
    assert sleeps and sleeps[0] > 0


def test_409_persistent_caps_and_fails(env):
    """409 持续在途：重查封顶后失败留痕，不发更多单。"""
    store, idem, sleeps = env
    client = ScriptedClient([_in_flight_error()] * (IN_FLIGHT_RECHECK_LIMIT + 2))
    retrier = WritebackRetrier(client, idem, sleep=sleeps.append, in_flight_limit=IN_FLIGHT_RECHECK_LIMIT)
    attempt = retrier.writeback(BODY, KEY, operator="E1001")

    assert attempt.outcome == "失败"
    assert attempt.error_code == ERR_409_IN_FLIGHT
    # 重查封顶：首次 + in_flight_limit 次重查
    assert client.calls == IN_FLIGHT_RECHECK_LIMIT + 1
    assert attempt.attempts == client.calls
    # 去重表落失败态（错误码留痕）
    record = idem.get(KEY)
    assert record["state"] == "失败"
    assert record["error_code"] == ERR_409_IN_FLIGHT


# ---------------------------------------------------------------- 422 人工复核


def test_422_fingerprint_conflict_no_auto_retry(env):
    """422 同键异指纹：批次输入变化 → 报错要求人工复核，不自动重投（零出站）。"""
    store, idem, sleeps = env
    client = ScriptedClient([{"receipt_id": "X", "status_code": 201, "error_code": "", "message": ""}])
    retrier = WritebackRetrier(client, idem, sleep=sleeps.append)

    # 先用指纹 A 占键完成
    first = retrier.writeback(BODY, KEY, operator="E1001")
    assert first.outcome == "成功"

    # 同键换指纹 B → 422 语义，人工复核，客户端不再被调用
    changed_body = dict(BODY, recurrence_count=99)
    attempt = retrier.writeback(changed_body, KEY, operator="E1001")
    assert attempt.outcome == "人工复核"
    assert attempt.error_code == ERR_FINGERPRINT_CONFLICT
    assert "422" in attempt.message
    assert client.calls == 1, "422 不得自动重投"
    # 原记录不被篡改：仍是首次成功的回执与完成态
    record = idem.get(KEY)
    assert record["state"] == "已完成"
    assert record["receipt_id"] == "X"


def test_in_flight_key_rejected_before_outbound(env):
    """在途键：本地去重表先于出站——重复提交零出站。"""
    store, idem, sleeps = env
    client = ScriptedClient([{"receipt_id": "X", "status_code": 201, "error_code": "", "message": ""}])
    retrier = WritebackRetrier(client, idem, sleep=sleeps.append)
    idem.begin(KEY, compute_fingerprint(BODY), operator="E1001")  # 先占键（在途）

    attempt = retrier.writeback(BODY, KEY, operator="E1002")
    assert attempt.outcome == "在途封顶"
    assert attempt.error_code == ERR_KEY_IN_FLIGHT
    assert client.calls == 0, "在途键不得出站"


# ---------------------------------------------------------------- 超时退避


def test_timeout_retries_at_most_twice_with_same_key(env):
    """超时：指数退避重试 ≤2 次（重投带原幂等键），第三次成功。"""
    store, idem, sleeps = env
    client = ScriptedClient([
        _timeout_error(),
        _timeout_error(),
        {"receipt_id": "ITSM-EXAMPLE-7002", "status_code": 201, "error_code": "", "message": "ok"},
    ])
    retrier = WritebackRetrier(client, idem, sleep=sleeps.append)
    attempt = retrier.writeback(BODY, KEY, operator="E1001")

    assert attempt.outcome == "成功"
    assert attempt.attempts == 3
    assert client.calls == 3
    assert client.keys == [KEY, KEY, KEY], "重投必须带原幂等键"
    # 指数退避：0.5 → 1.0
    assert sleeps == [0.5, 1.0]


def test_timeout_persistent_fails_with_full_audit(env):
    """超时持续：重试封顶后失败，留痕含错误码/请求 id/耗时/重试次数。"""
    store, idem, sleeps = env
    client = ScriptedClient([_timeout_error()] * 10)
    retrier = WritebackRetrier(client, idem, sleep=sleeps.append)
    attempt = retrier.writeback(BODY, KEY, operator="E1001")

    assert attempt.outcome == "失败"
    assert attempt.error_code == ERR_TIMEOUT
    # 重试次数不超过 2：最多 1 + 2 = 3 次出站
    assert client.calls == 1 + MAX_RETRIES
    assert attempt.attempts == 3
    assert attempt.request_id.startswith("wb-")
    assert attempt.duration_ms >= 0
    assert idem.get(KEY)["state"] == "失败"


def test_retryable_and_non_retryable_split(env):
    """可重试集合只含超时/限流/5xx；凭据类错误不重试。"""
    store, idem, sleeps = env
    client = ScriptedClient([
        ItsmClientError(ERR_CREDENTIAL_INVALID, "凭据无效", status_code=401),
    ] * 5)
    retrier = WritebackRetrier(client, idem, sleep=sleeps.append)
    attempt = retrier.writeback(BODY, KEY, operator="E1001")
    assert attempt.outcome == "失败"
    assert attempt.error_code == ERR_CREDENTIAL_INVALID
    assert client.calls == 1, "凭据无效立即停，不重试"
    assert sleeps == []


# ---------------------------------------------------------------- 部分成功与操作账


def test_batch_partial_success_registers_and_lists_failures(env):
    """部分成功：成功条目登记（回调），失败条目进失败清单，计数都进摘要。"""
    store, idem, sleeps = env
    registered: List[str] = []

    class MixedClient:
        def __init__(self) -> None:
            self.calls = 0

        def create_incident(self, body: Dict[str, Any], idempotency_key: str) -> Dict[str, Any]:
            self.calls += 1
            if body.get("recurrence_count") == 99:  # 第二条失败
                raise _timeout_error()
            return {"receipt_id": f"ITSM-{idempotency_key[-4:]}", "status_code": 201,
                    "error_code": "", "message": "ok"}

    client = MixedClient()
    retrier = WritebackRetrier(client, idem, sleep=sleeps.append)
    runner = WritebackBatchRunner(retrier, store=store)

    items = [
        {"body": dict(BODY, recurrence_count=1), "idempotency_key": "k-batch-1",
         "operator": "E1001", "cluster_id": "c1"},
        {"body": dict(BODY, recurrence_count=99), "idempotency_key": "k-batch-2",
         "operator": "E1001", "cluster_id": "c2"},
        {"body": dict(BODY, recurrence_count=2), "idempotency_key": "k-batch-3",
         "operator": "E1001", "cluster_id": "c3"},
    ]
    summary = runner.run_batch(items, on_success=lambda item, attempt: registered.append(item["cluster_id"]))

    assert summary.total == 3
    assert summary.succeeded == 2
    assert summary.failed == 1
    assert registered == ["c1", "c3"], "成功条目登记"
    # 失败条目落操作账：错误码/请求 id/耗时/重试次数齐备
    ops = store.fetch_ops()
    failed_ops = [op for op in ops if op["result"] == "失败"]
    assert len(failed_ops) == 1
    failed = failed_ops[0]
    assert failed["error_code"] == ERR_TIMEOUT
    assert failed["request_id"].startswith("wb-")
    assert failed["duration_ms"] >= 0
    assert failed["attempts"] == 1 + MAX_RETRIES
    assert failed["object_id"] == "c2"
    # 摘要计数可复核：总出站尝试 = 成功 1 + 失败 3（1+2 重试）+ 成功 1 = 5
    assert summary.summary()["total_attempts"] == 5


def test_replay_counts_separately(env):
    """重放单独计数：见键已完成不算新成功，也不发第二张单。"""
    store, idem, sleeps = env
    client = ScriptedClient([{"receipt_id": "ITSM-EXAMPLE-7003", "status_code": 201,
                              "error_code": "", "message": "ok"}])
    retrier = WritebackRetrier(client, idem, sleep=sleeps.append)
    runner = WritebackBatchRunner(retrier, store=store)

    items = [{"body": BODY, "idempotency_key": KEY, "operator": "E1001", "cluster_id": "c1"}]
    first = runner.run_batch(items)
    assert first.succeeded == 1
    second = runner.run_batch(items)
    assert second.replayed == 1
    assert second.succeeded == 0
    assert client.calls == 1, "重放不得出站"


def test_no_receipt_is_failure_not_registration(env):
    """2xx 无回执号：不臆造存储确认——失败留痕、去重表失败态。"""
    store, idem, sleeps = env
    client = ScriptedClient([{"receipt_id": "", "status_code": 202, "error_code": "ITSM_NO_RECEIPT",
                              "message": "受理中"}])
    retrier = WritebackRetrier(client, idem, sleep=sleeps.append)
    attempt = retrier.writeback(BODY, KEY, operator="E1001")
    assert attempt.outcome == "失败"
    assert attempt.error_code == "ITSM_NO_RECEIPT"
    assert idem.get(KEY)["state"] == "失败"