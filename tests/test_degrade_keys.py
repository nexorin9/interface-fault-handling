"""任务 30：归簇键三段退化与退化提示测试。

断言组对齐 task.json id 30 的 steps：缺标准化码走第 2 级、缺摘要走第 3 级、
各级退化标识正确写入产物、各级占比可统计、第 3 级低置信簇标「需人工裁定」。
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict

import pytest

from ifh.engine.cluster_keys import (
    LEVEL_1,
    LEVEL_2,
    LEVEL_3,
    LEVEL_NONE,
    canonical_text,
    cluster_key_for,
    cluster_with_levels,
)


def _digest(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _fact(**overrides: Any) -> Dict[str, Any]:
    fact = {
        "fact_ref": "f-default",
        "interface_code": "HIS-ORDER-SUBMIT",
        "raw_error_code": "ORA-12154",
        "error_text": "数据库连接超时",
        "payload_digest": _digest('{"order_type":"OUTPATIENT"}'),
    }
    fact.update(overrides)
    return fact


def test_full_key_is_level_1():
    """全键（接口码+标准化码+摘要）→ 第 1 级。"""
    digest = _digest('{"order_type":"OUTPATIENT"}')
    key = cluster_key_for(_fact())
    assert key.level == LEVEL_1
    assert key.key == f"HIS-ORDER-SUBMIT|CONN_TIMEOUT|{digest}"
    assert key.reason == ""


def test_missing_normalized_code_degrades_to_level_2():
    """缺标准化码（空码且文案派生不出）→ 第 2 级（接口码+摘要），退化原因显式。"""
    fact = _fact(raw_error_code="", error_text="某个完全没见过的错误描述 xyzzy")
    key = cluster_key_for(fact)
    assert key.level == LEVEL_2
    assert key.key.startswith("HIS-ORDER-SUBMIT|")
    assert key.key.count("|") == 1  # 接口码+摘要两段
    assert "第 2 级" in key.reason


def test_unknown_vendor_code_degrades_to_level_2():
    """未知厂商码（字典没覆盖）视同标准化码缺失 → 第 2 级。"""
    fact = _fact(raw_error_code="CERT-EXP-77", error_text="证书校验失败")
    key = cluster_key_for(fact)
    assert key.level == LEVEL_2
    assert "未知厂商码" in key.reason or "第 2 级" in key.reason


def test_missing_digest_degrades_to_level_3_and_marks_human():
    """摘要缺失 → 第 3 级（接口码+文案标准串）；低置信簇标「需人工裁定」不自动合并。"""
    facts = [
        _fact(fact_ref="f1", payload_digest="", error_text="订单提交接口连接超时，等待 30 秒"),
        _fact(fact_ref="f2", payload_digest="", error_text="订单提交接口连接超时，等待 30 秒"),  # 同文案
        _fact(fact_ref="f3", payload_digest="", error_text="完全不同的另一种错误"),
    ]
    result = cluster_with_levels(facts)
    levels = {k.fact_ref: k.level for k in result.keys}
    assert levels == {"f1": LEVEL_3, "f2": LEVEL_3, "f3": LEVEL_3}
    # 同文案标准串 → 同簇；不同文案 → 不同簇
    by_key: Dict[str, list] = {}
    for group in result.groups:
        by_key[group.key] = group
    assert len(result.groups) == 2
    # 第 3 级一律 needs_human
    assert all(group.needs_human for group in result.groups)
    assert all("需人工裁定" in group.note for group in result.groups)
    assert all("第 3 级" in group.note for group in result.groups)


def test_level_markers_written_into_artifact():
    """各级退化标识正确写入产物（每条键带 level 与 reason，可序列化）。"""
    result = cluster_with_levels([
        _fact(fact_ref="a"),                                   # L1
        _fact(fact_ref="b", raw_error_code="", error_text=" xyzzy 没见过"),  # L2
        _fact(fact_ref="c", payload_digest="", error_text="锁等待超时"),     # L3
        _fact(fact_ref="d", interface_code=""),                # L0 无法归簇
    ])
    payload = [k.to_dict() for k in result.keys]
    by_ref = {row["fact_ref"]: row for row in payload}
    assert by_ref["a"]["level"] == LEVEL_1
    assert by_ref["b"]["level"] == LEVEL_2 and by_ref["b"]["reason"]
    assert by_ref["c"]["level"] == LEVEL_3 and "人工裁定" in by_ref["c"]["reason"]
    assert by_ref["d"]["level"] == LEVEL_NONE and "接口码缺失" in by_ref["d"]["reason"]
    assert by_ref["d"]["key"] == ""  # 不静默造键
    # 产物摘要含级次分布与占比
    summary = result.summary()
    assert summary["level_distribution"][LEVEL_1] == 1
    assert summary["level_distribution"][LEVEL_NONE] == 1


def test_level_ratios_sum_to_one():
    """各级占比可统计且和为 1。"""
    result = cluster_with_levels([
        _fact(fact_ref="a"),
        _fact(fact_ref="b", raw_error_code="", error_text=" xyzzy"),
        _fact(fact_ref="c", payload_digest="", error_text="锁等待"),
        _fact(fact_ref="d", payload_digest="", error_text="锁等待"),
    ])
    ratios = result.level_ratios()
    assert ratios[LEVEL_1] == 0.25
    assert ratios[LEVEL_2] == 0.25
    assert ratios[LEVEL_3] == 0.5
    assert sum(ratios.values()) == pytest.approx(1.0)


def test_canonical_text_unifies_width_and_case():
    """文案标准串：全角半角统一 + 空白折叠 + casefold（与清洗层同口径）。"""
    assert canonical_text("连接超时，等待３０秒") == canonical_text("连接超时,等待30秒")
    assert canonical_text("ORA-12154") == canonical_text("ora-12154")
    # 同一文案标准串 → 同键；不同文案 → 不同键
    k1 = cluster_key_for(_fact(fact_ref="x", payload_digest="", error_text="连接超时，等待３０秒"))
    k2 = cluster_key_for(_fact(fact_ref="y", payload_digest="", error_text="连接超时,等待30秒"))
    assert k1.key == k2.key
    k3 = cluster_key_for(_fact(fact_ref="z", payload_digest="", error_text="锁等待超时"))
    assert k3.key != k1.key


def test_level_1_and_2_groups_not_marked_human():
    """第 1/2 级键（摘要在）不标需人工裁定——退化提示只针对弱键。"""
    result = cluster_with_levels([
        _fact(fact_ref="a"),
        _fact(fact_ref="b", raw_error_code="", error_text=" xyzzy"),
    ])
    for group in result.groups:
        assert group.needs_human is False
        assert "第 3 级" not in group.note