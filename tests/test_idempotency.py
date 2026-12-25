"""任务 45：幂等键计算与本地去重表测试。

断言组对齐 task.json id 45 的 steps：同键同指纹复用回执、同键不同指纹报 422、
并发提交同键只落一条；另加键规范化口径、失败重试、唯一约束。
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import List

import pytest

from ifh.storage.store import EvidenceStore
from ifh.writeback.idempotency import (
    ERR_FINGERPRINT_CONFLICT,
    ERR_KEY_IN_FLIGHT,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_IN_FLIGHT,
    IdempotencyConflict,
    IdempotencyStore,
    compute_fingerprint,
    compute_idempotency_key,
)


@pytest.fixture()
def store(tmp_path: Path) -> EvidenceStore:
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


@pytest.fixture()
def idempotency(store) -> IdempotencyStore:
    return IdempotencyStore(store.connect())


# ---------------------------------------------------------------- 键与指纹规范化


def test_key_normalization_fixed_order_and_separator():
    """幂等键口径：字段顺序固定、分隔符固定 |、sha256 64 位。"""
    key = compute_idempotency_key("HIS-ORDER-SUBMIT", "CONN_TIMEOUT", "a1b2c3d4e5f6a7b8", "2026-12-28")
    assert len(key) == 64
    assert all(c in "0123456789abcdef" for c in key)
    # 同输入同键（确定性）
    assert key == compute_idempotency_key("HIS-ORDER-SUBMIT", "CONN_TIMEOUT", "a1b2c3d4e5f6a7b8", "2026-12-28")
    # 字段顺序变了 → 键不同（顺序写死）
    other_order = compute_idempotency_key("CONN_TIMEOUT", "HIS-ORDER-SUBMIT", "a1b2c3d4e5f6a7b8", "2026-12-28")
    assert other_order != key
    # 空值以空串参与（口径唯一）
    empty_key = compute_idempotency_key("", "", "", "")
    assert len(empty_key) == 64
    # 首尾空白不参与键
    assert compute_idempotency_key(" HIS-ORDER-SUBMIT ", "CONN_TIMEOUT", "a1b2c3d4e5f6a7b8", "2026-12-28") == key


def test_fingerprint_key_order_insensitive():
    """指纹：同内容同指纹，键序不影响；内容变指纹变。"""
    body_a = {"title": "t", "interface_code": "HIS", "recurrence_count": 2}
    body_b = {"recurrence_count": 2, "interface_code": "HIS", "title": "t"}
    assert compute_fingerprint(body_a) == compute_fingerprint(body_b)
    body_c = dict(body_a, recurrence_count=3)
    assert compute_fingerprint(body_c) != compute_fingerprint(body_a)


# ---------------------------------------------------------------- 去重表行为


def test_same_key_same_fingerprint_replays_receipt(idempotency):
    """同键同指纹：完成后再见键直接重放回执号，不再发第二张单。"""
    key = compute_idempotency_key("HIS-ORDER-SUBMIT", "CONN_TIMEOUT", "d1", "2026-12-28")
    fp = compute_fingerprint({"title": "t"})

    first = idempotency.begin(key, fp, operator="E1001")
    assert first.outcome == "started"
    idempotency.complete(key, "ITSM-EXAMPLE-0001")

    second = idempotency.begin(key, fp, operator="E1001")
    assert second.outcome == "replayed"
    assert second.receipt_id == "ITSM-EXAMPLE-0001"
    assert "重放回执号" in second.message
    # 去重表只有一条
    assert idempotency.count() == 1
    record = idempotency.get(key)
    assert record["state"] == STATE_COMPLETED
    assert record["receipt_id"] == "ITSM-EXAMPLE-0001"


def test_same_key_different_fingerprint_reports_422(idempotency):
    """同键不同指纹：批次输入变了 → 422 语义，交人工复核，不自动重投。"""
    key = compute_idempotency_key("HIS-ORDER-SUBMIT", "CONN_TIMEOUT", "d1", "2026-12-28")
    idempotency.begin(key, compute_fingerprint({"v": 1}), operator="E1001")
    idempotency.complete(key, "ITSM-EXAMPLE-0002")

    with pytest.raises(IdempotencyConflict) as exc_info:
        idempotency.begin(key, compute_fingerprint({"v": 2}), operator="E1001")
    assert exc_info.value.error_code == ERR_FINGERPRINT_CONFLICT
    assert "422" in exc_info.value.message
    # 原记录不被篡改
    record = idempotency.get(key)
    assert record["state"] == STATE_COMPLETED
    assert record["receipt_id"] == "ITSM-EXAMPLE-0002"


def test_in_flight_key_rejected(idempotency):
    """在途键：拒绝重复提交（409 语义），等待前一次出站结果。"""
    key = compute_idempotency_key("LIS-REPORT-QUERY", "FIELD_MISSING", "d2", "2026-12-28")
    fp = compute_fingerprint({"title": "t"})
    idempotency.begin(key, fp, operator="E1001")

    with pytest.raises(IdempotencyConflict) as exc_info:
        idempotency.begin(key, fp, operator="E1002")
    assert exc_info.value.error_code == ERR_KEY_IN_FLIGHT
    assert "409" in exc_info.value.message
    assert idempotency.count() == 1


def test_failed_key_allows_same_fingerprint_retry(idempotency):
    """失败键：同键同指纹允许重试（退避重试带原幂等键，任务 47 用）。"""
    key = compute_idempotency_key("EMR-DOC-SUBMIT", "BAD_GATEWAY", "d3", "2026-12-28")
    fp = compute_fingerprint({"title": "t"})
    idempotency.begin(key, fp, operator="E1001")
    idempotency.fail(key, "ITSM_TIMEOUT")
    assert idempotency.get(key)["state"] == STATE_FAILED

    retry = idempotency.begin(key, fp, operator="E1001")
    assert retry.outcome == "started"
    record = idempotency.get(key)
    assert record["state"] == STATE_IN_FLIGHT
    assert record["attempts"] == 2


def test_complete_requires_receipt(idempotency):
    """完成态必须带回执号：不凭本地状态假装已落库。"""
    key = compute_idempotency_key("RIS-IMAGE-UPLOAD", "CONN_POOL_EXHAUSTED", "d4", "2026-12-28")
    idempotency.begin(key, compute_fingerprint({}), operator="E1001")
    with pytest.raises(ValueError):
        idempotency.complete(key, "")


def test_unique_constraint_concurrent_same_key_only_one_row(tmp_path):
    """并发提交同键只落一条：唯一约束在数据库层跨连接生效，后到者拒（409 语义）。

    每个线程用**自己的连接**（SQLite 连接默认线程绑定；跨连接并发才是真实
    并发形态——后台 worker 与界面线程各持连接）。
    """
    key = compute_idempotency_key("HIS-ORDER-SUBMIT", "CONN_TIMEOUT", "d5", "2026-12-28")
    fp = compute_fingerprint({"title": "t"})
    db_path = tmp_path / "concurrent.db"

    results: List[str] = []
    errors: List[str] = []
    barrier = threading.Barrier(2)

    def worker(operator: str) -> None:
        store = EvidenceStore(db_path)
        store.migrate()
        idem = IdempotencyStore(store.connect())
        try:
            barrier.wait(timeout=5)
            outcome = idem.begin(key, fp, operator=operator)
            results.append(outcome.outcome)
        except IdempotencyConflict as exc:
            errors.append(exc.error_code)
        except Exception as exc:  # pragma: no cover
            errors.append(f"unexpected:{exc}")
        finally:
            store.close()

    threads = [threading.Thread(target=worker, args=(f"E{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    checker = EvidenceStore(db_path)
    assert checker.connect().execute(
        "SELECT COUNT(*) AS n FROM idempotency_keys",
    ).fetchone()["n"] == 1, "并发同键只落一条"
    checker.close()
    assert len(results) + len(errors) == 2
    # 一条 started，另一条被拒（在途 409 语义）——唯一约束保证不可能两条都 started
    assert results.count("started") == 1
    assert ERR_KEY_IN_FLIGHT in errors


def test_dedup_table_unique_constraint_at_db_layer(store):
    """去重表唯一约束在数据库层：直接重复 INSERT 被拒。"""
    connection = store.connect()
    connection.execute(
        "INSERT INTO idempotency_keys (idempotency_key, fingerprint, state, created_at, updated_at) "
        "VALUES ('k1', 'f1', '在途', 't', 't')",
    )
    connection.commit()
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO idempotency_keys (idempotency_key, fingerprint, state, created_at, updated_at) "
            "VALUES ('k1', 'f2', '在途', 't', 't')",
        )