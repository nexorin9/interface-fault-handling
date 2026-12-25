"""任务 28：边界用例集测试（七类脏输入各两条，行为约束不计入精度）。

每条样例按 check 类型分派到对应引擎组件断言期望行为：

- ``kernel``：判定内核 judge_case → 期望判定词表；
- ``clean``：文案清洗 clean_error_text → 形态/异常标记/偏移回指/不可解析；
- ``file_drop``：文件投递 adapter → 乱码行标不可解析、其余行照常。

边界集与金标准集（tests/gold/）、压力集（tests/stress/）物理分开；
**只有金标准集参与混淆矩阵计算**（test_boundary_set_not_in_confusion_matrix 守住）。
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ifh.adapters.file_drop import read_drop_file
from ifh.engine.clean import clean_error_text
from ifh.engine.cluster import (
    VERDICT_AMBIGUOUS,
    VERDICT_CLUSTER,
    VERDICT_NO_PRECEDENT,
    VERDICT_SPLIT,
    judge_case,
)
from ifh.models import ParseStatus

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BOUNDARY_PATH = PROJECT_ROOT / "tests" / "boundary" / "boundary_cases.jsonl"
GOLD_PATH = PROJECT_ROOT / "tests" / "gold" / "cases.jsonl"
MATRIX_PATH = PROJECT_ROOT / "reports" / "gold-matrix.json"

EXPECTED_BEHAVIORS = {
    "应派生并归簇", "应拒判", "可清洗可回指", "应拆分",
    "应标归属歧义", "应退化归簇", "应标不可解析",
}


@pytest.fixture(scope="module")
def boundary_cases() -> List[Dict[str, Any]]:
    assert BOUNDARY_PATH.is_file(), "缺边界用例集 tests/boundary/boundary_cases.jsonl"
    return [json.loads(line) for line in BOUNDARY_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_seven_kinds_two_each(boundary_cases):
    """七类边界各两条，共 14 条；期望行为词表封闭。"""
    kinds: Dict[str, int] = {}
    for case in boundary_cases:
        kinds[case["boundary"]] = kinds.get(case["boundary"], 0) + 1
        assert case["expected_behavior"] in EXPECTED_BEHAVIORS
        assert case["case_id"].startswith("B-")
    assert len(kinds) == 7
    assert set(kinds.values()) == {2}, kinds
    assert sum(kinds.values()) == 14


def _run_kernel_case(payload: Dict[str, Any]):
    return judge_case(payload.get("case_id", "B"), payload["current"], payload["priors"])


def test_kernel_boundary_cases(boundary_cases):
    """判定类边界：派生归簇/拒判/拆分/归属歧义/退化归簇 行为约束。"""
    for case in boundary_cases:
        if case["check"] != "kernel":
            continue
        judgement = _run_kernel_case({**case["payload"], "case_id": case["case_id"]})
        behavior = case["expected_behavior"]
        if behavior == "应派生并归簇":
            assert judgement.verdict == VERDICT_CLUSTER, (case["case_id"], judgement.reasons)
            assert judgement.normalized_error_code == "CONN_TIMEOUT"
        elif behavior == "应拒判":
            assert judgement.verdict == VERDICT_NO_PRECEDENT, (case["case_id"], judgement.reasons)
        elif behavior == "应拆分":
            assert judgement.verdict == VERDICT_SPLIT, (case["case_id"], judgement.reasons)
        elif behavior == "应标归属歧义":
            assert judgement.verdict == VERDICT_AMBIGUOUS, (case["case_id"], judgement.reasons)
        elif behavior == "应退化归簇":
            assert judgement.verdict == VERDICT_CLUSTER, (case["case_id"], judgement.reasons)
            assert judgement.cluster_id == "CL-LISRQ-LOCK"
        else:  # pragma: no cover - 词表封闭
            pytest.fail(f"未知期望行为 {behavior}")


def test_clean_boundary_cases(boundary_cases):
    """清洗类边界：堆栈/HTML 可清洗可回指；乱码字节标不可解析。"""
    for case in boundary_cases:
        if case["check"] != "clean":
            continue
        payload = case["payload"]
        if "bytes_hex" in payload:
            result = clean_error_text(bytes.fromhex(payload["bytes_hex"]))
            assert result.unparseable, case["case_id"]
            assert result.failure_code == "ROW_UNDECODABLE"
            assert result.normalized_text == ""
            continue
        # text 类：堆栈/HTML
        result = clean_error_text(payload["text"])
        assert not result.unparseable, case["case_id"]
        if case["boundary"] == "堆栈片段":
            assert result.form == "stack"
            assert result.exception_type, "应提取异常类型"
            assert result.app_frame, "应提取首个应用帧"
        else:
            assert result.form == "html"
            assert "<" not in result.normalized_text, "应去标签"
        # 偏移回指纪律
        for fragment in result.fragments:
            assert payload["text"][fragment.start:fragment.end] == fragment.text


def test_file_drop_boundary_case(boundary_cases, tmp_path):
    """文件投递边界：乱码行标不可解析并计数，其余行照常入库。"""
    import csv

    for case in boundary_cases:
        if case["check"] != "file_drop":
            continue
        src = tmp_path / "boundary_garbage.csv"
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(["日志时间", "接口编码", "错误码", "错误描述", "请求报文"])
        writer.writerow(["2026-12-15T16:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154",
                         "连接超时", '{"order_type":"OUTPATIENT"}'])
        # 正常行按 UTF-8 落盘，乱码行直接拼原始坏字节（双编码都解不出）
        src.write_bytes(buf.getvalue().encode("utf-8")
                        + bytes.fromhex(case["payload"]["garbage_line_hex"]) + b"\r\n")
        result = read_drop_file(src)
        assert len(result.events) == 1, "正常行照常入库"
        assert result.events[0].parse_status == ParseStatus.OK.value
        failure_codes = [f.error_code for f in result.failures]
        assert "ROW_UNDECODABLE" in failure_codes, \
            f"乱码行应标不可解析：{failure_codes}"
        assert result.failure_count >= 1


def test_boundary_set_not_in_confusion_matrix(boundary_cases):
    """边界集不计入混淆矩阵：只有金标准集参与精度统计。"""
    # 物理分开：边界集在金标准目录之外
    assert PROJECT_ROOT / "tests" / "boundary" != GOLD_PATH.parent
    assert BOUNDARY_PATH.parent.name == "boundary"
    assert GOLD_PATH.parent.name == "gold"
    # gold-matrix.json 的逐例明细全部是 GOLD-* 编号，没有 B-* 边界样例
    if MATRIX_PATH.is_file():
        matrix = json.loads(MATRIX_PATH.read_text(encoding="utf-8"))
        case_ids = [row["case_id"] for row in matrix["per_case"]]
        assert all(cid.startswith("GOLD-") for cid in case_ids), "混淆矩阵混入了非金标准样例"
        assert not any(cid.startswith("B-") for cid in case_ids)
    # 边界样例的 expected_behavior 不在判定词表里（行为约束 ≠ 精度判定）
    from ifh.engine.cluster import VERDICTS

    for case in boundary_cases:
        assert case["expected_behavior"] not in VERDICTS