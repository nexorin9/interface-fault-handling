"""任务 54：脱敏运行时校验测试（事实层与日志都不落患者可识别明细）。

断言组对齐 task.json id 54 的 steps：各类标识符（姓名/住院号/门诊号/身份证/
手机号/处方号/银行卡/工号占位）入库后不含原值；运行时校验命中时报错并拒写。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ifh.models import FaultFact
from ifh.redaction import (
    FACT_TEXT_FIELDS,
    RedactionGuard,
    RedactionRejectionError,
    is_valid_staff_id,
    redact_fact_fields,
    redact_text,
    scan_text,
    verify_redaction,
)
from ifh.storage.store import EvidenceStore

AT = "2026-12-31T09:00:00+08:00"

#: 八类标识符的样例原文 → 应出现的占位符。
IDENTIFIER_CASES = [
    ("身份证", "身份证号 11010519491231002X 已登记", "[身份证已脱敏]", "11010519491231002X"),
    ("银行卡", "银行卡 6228480012345678901 扣款失败", "[银行卡已脱敏]", "6228480012345678901"),
    ("手机号", "联系手机 13900001111 核实", "[手机号已脱敏]", "13900001111"),
    ("住院号", "住院号:ZY12345678 床位紧张", "[住院号已脱敏]", "ZY12345678"),
    ("门诊号", "门诊号:MZ00998877 复诊", "[门诊号已脱敏]", "MZ00998877"),
    ("处方号", "处方号:RX20260001 发药", "[处方号已脱敏]", "RX20260001"),
    ("姓名", "患者张三 医嘱未执行", "[姓名已脱敏]", "张三"),
]


def _fact(fact_id: str, error_text: str, **overrides) -> FaultFact:
    base = dict(
        fact_id=fact_id,
        event_time=AT, ingest_time=AT,
        interface_code="HIS-ORDER-SUBMIT", caller_system="HIS",
        raw_error_code="ORA-12154", normalized_error_code="CONN_TIMEOUT",
        error_text=error_text,
        payload_digest="d" * 16, payload_shape="order_type",
        source_ref="drop.csv", source_line=2, batch_date="2026-12-31",
        source_kind="file_drop",
    )
    base.update(overrides)
    return FaultFact(**base)


@pytest.fixture()
def store(tmp_path: Path) -> EvidenceStore:
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


# ---------------------------------------------------------------- 脱敏规则覆盖


@pytest.mark.parametrize("label,text,placeholder,original", IDENTIFIER_CASES)
def test_identifier_redacted_before_storage(store, label, text, placeholder, original):
    """各类标识符入库后不含原值：写入前统一过脱敏，原值被占位符替换。"""
    guard = RedactionGuard()
    fact = _fact(f"fact-{label}", text)
    guard.write(store, fact)

    stored = store.get_fact(f"fact-{label}")
    assert stored is not None
    assert original not in stored.error_text, f"{label} 原值不得落库"
    assert placeholder in stored.error_text, f"{label} 应被替换为占位符"
    # 回查无命中
    assert verify_redaction(stored.error_text) == []


def test_redact_text_covers_all_identifiers():
    """redact_text 对八类标识符逐一遮取值（不遮结构）。"""
    for label, text, placeholder, original in IDENTIFIER_CASES:
        redacted = redact_text(text)
        assert original not in redacted, f"{label} 未遮住"
        assert placeholder in redacted, f"{label} 占位符缺失"


def test_staff_id_placeholder_rule():
    """工号占位规则：处置人只落工号，含中文姓名一律判非法（拒收而非遮）。"""
    assert is_valid_staff_id("E2002") is True
    assert is_valid_staff_id("ops-01") is True
    assert is_valid_staff_id("张三") is False, "姓名不得作为工号占位"
    assert is_valid_staff_id("") is False


def test_redact_fact_fields_masks_all_text_columns():
    """写入前统一脱敏覆盖全部文本字段（不只 error_text）。"""
    fact = _fact(
        "fact-multi",
        "接口超时",
        summary="患者李四 联系 13900002222",
        handled_by="E1001",
    )
    redacted = redact_fact_fields(fact)
    assert "李四" not in redacted.summary
    assert "13900002222" not in redacted.summary
    assert "[姓名已脱敏]" in redacted.summary
    assert "[手机号已脱敏]" in redacted.summary
    # 工号本身合法，不被遮
    assert redacted.handled_by == "E1001"
    # 原 fact 不被篡改（frozen dataclass，replace 返回新对象）
    assert "李四" in fact.summary


# ---------------------------------------------------------------- 运行时校验拒写


def test_runtime_validation_rejects_unredacted_fact(store):
    """运行时校验命中时报错并拒写：未脱敏的漏网事实被拦下，不入库。"""
    guard = RedactionGuard()
    fact = _fact("fact-leak", "联系 13812345678 处理，住院号:ZY87654321")
    # redact=False 模拟「绕过统一脱敏」的漏网路径 → 只回查 → 拒写
    with pytest.raises(RedactionRejectionError) as exc_info:
        guard.write(store, fact, redact=False)
    assert exc_info.value.error_code == "REDACTION_REJECTED"
    assert "13812345678" in str(exc_info.value.findings) or any(
        f.label == "手机号" for f in exc_info.value.findings)
    # 拒写：事实库没有这条
    assert store.get_fact("fact-leak") is None
    assert store.fact_count() == 0


def test_verify_redaction_findings_no_original_value():
    """回查只报类别与计数，不返回原值（避免回查本身二次泄漏）。"""
    findings = verify_redaction("患者王五 手机 13712344321 身份证 11010519491231002X")
    labels = {f.label for f in findings}
    assert "姓名" in labels
    assert "手机号" in labels
    assert "身份证" in labels
    # 发现里不含原值
    for finding in findings:
        assert "13712344321" not in str(finding)
        assert "11010519491231002X" not in str(finding)


def test_sample_rate_skips_some_checks():
    """抽样回查：sample_rate < 1 时按索引抽样（默认全查）。"""
    guard_full = RedactionGuard(sample_rate=1.0)
    assert all(guard_full.should_sample(i) for i in range(10))
    guard_half = RedactionGuard(sample_rate=0.5)
    sampled = [i for i in range(10) if guard_half.should_sample(i)]
    assert len(sampled) == 5, "半抽样率应查一半"
    with pytest.raises(ValueError):
        RedactionGuard(sample_rate=0.0)


def test_scan_text_clean_after_redaction():
    """脱敏后 scan_text 回查干净（写入路径与校验路径同口径）。"""
    dirty = "住院号:ZY11112222 患者赵六 银行卡 6228480012345678901"
    assert scan_text(dirty), "脏文本应有命中"
    clean = redact_text(dirty)
    assert scan_text(clean) == [], "脱敏后应无命中"