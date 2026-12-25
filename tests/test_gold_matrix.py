"""任务 6：判定内核 v1 与混淆矩阵门槛测试。

- 内核规则逐类断言（歧义/字段缺失/非故障/无先例/冲突/拆分/归簇）；
- 金标准全量评测：三数达门槛（precision ≥ 0.90、recall ≥ 0.85、误挂率 ≤ 0.10）；
- reports/gold-matrix.json 与 reports/baseline-vs-model.md 落盘且可复核。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ifh.engine.cluster import (  # noqa: E402
    VERDICT_AMBIGUOUS,
    VERDICT_CLUSTER,
    VERDICT_CONFLICT,
    VERDICT_FIELD_MISSING,
    VERDICT_NO_PRECEDENT,
    VERDICT_NOT_FAULT,
    VERDICT_SPLIT,
    judge_case,
)
from ifh.engine.evaluate import evaluate_gold, write_baseline_vs_model, write_gold_matrix  # noqa: E402

GOLD_PATH = PROJECT_ROOT / "tests" / "gold" / "cases.jsonl"
REPORT_PATH = PROJECT_ROOT / "reports" / "gold-matrix.json"
BASELINE_PATH = PROJECT_ROOT / "reports" / "baseline-vs-model.md"


@pytest.fixture(scope="module")
def gold_cases() -> list[dict]:
    return [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def _case(cases: list[dict], case_id: str) -> dict:
    return next(c for c in cases if c["case_id"] == case_id)


def _judge(cases: list[dict], case_id: str):
    case = _case(cases, case_id)
    return judge_case(case_id, case["input"]["current"], case["input"]["priors"])


# ---------------------------------------------------------------- 规则逐类


def test_kernel_rules_cover_all_verdict_families(gold_cases):
    """七个判定族在金标准上各有样例且内核判定与人工标签一致。"""
    expectations = {
        VERDICT_CLUSTER: "GOLD-P01",
        VERDICT_NO_PRECEDENT: "GOLD-N01",
        VERDICT_FIELD_MISSING: "GOLD-N05",
        VERDICT_NOT_FAULT: "GOLD-N09",
        VERDICT_SPLIT: "GOLD-N17",
        VERDICT_CONFLICT: "GOLD-N23",
        VERDICT_AMBIGUOUS: "GOLD-N27",
    }
    for verdict, case_id in expectations.items():
        judgement = _judge(gold_cases, case_id)
        assert judgement.verdict == verdict, f"{case_id}: 期望 {verdict}，实际 {judgement.verdict}（{judgement.reasons}）"


def test_cluster_judgement_carries_cluster_id_and_reason(gold_cases):
    """归簇判定带簇号与可解释理由（人工复核要看得懂凭什么）。"""
    judgement = _judge(gold_cases, "GOLD-P02")
    assert judgement.verdict == VERDICT_CLUSTER
    assert judgement.cluster_id == "CL-HISOS-CONN"
    assert judgement.matched_prior_refs
    assert any("标准化码" in r for r in judgement.reasons)


def test_unknown_vendor_code_not_guessed(gold_cases):
    """未知厂商码（CERT-EXP）保留原值不猜语义 → 无先例，不硬挂旧簇。"""
    judgement = _judge(gold_cases, "GOLD-N02")
    assert judgement.verdict == VERDICT_NO_PRECEDENT
    assert judgement.normalized_error_code == "CERT-EXP"


def test_non_fault_requires_no_vendor_code(gold_cases):
    """非故障判定只作用于无厂商错误码的自愈/探针/演练文案。"""
    judgement = _judge(gold_cases, "GOLD-N16")
    assert judgement.verdict == VERDICT_NOT_FAULT
    # 有厂商码的故障不会被标记词误拒（P01 文案含「超时」但归簇）
    assert _judge(gold_cases, "GOLD-P01").verdict == VERDICT_CLUSTER


# ---------------------------------------------------------------- 全量评测


def test_gold_matrix_meets_thresholds(gold_cases):
    """三数达门槛：precision ≥ 0.90、recall ≥ 0.85、负样本误挂率 ≤ 0.10。"""
    report = evaluate_gold(gold_cases)
    m = report.metrics
    assert m["precision"] >= 0.90, m
    assert m["recall"] >= 0.85, m
    assert m["negative_misattachment_rate"] <= 0.10, m
    assert report.thresholds_passed
    # 60 例判定词表全对（基线 v1 的设计目标：确定性可判的样例零误判）
    assert m["verdict_matches"] == m["case_count"] == 60, [
        c for c in report.per_case if not c["verdict_match"]
    ]
    assert report.confusion == {"TP": 30, "FP": 0, "FN": 0, "TN": 30}


def test_reports_written_and_reproducible(gold_cases, tmp_path):
    """报告落盘：gold-matrix.json 含三数与逐例明细；baseline-vs-model.md 生成。"""
    report = evaluate_gold(gold_cases)
    matrix_path = write_gold_matrix(report, tmp_path / "gold-matrix.json")
    baseline_path = write_baseline_vs_model(report, tmp_path / "baseline-vs-model.md")
    payload = json.loads(matrix_path.read_text(encoding="utf-8"))
    assert payload["metrics"]["precision"] >= 0.90
    assert len(payload["per_case"]) == 60
    assert payload["rule_basis"]["R1"]["basis"].startswith("domain/corpus")
    assert "国卫医发〔2018〕8 号" in payload["rule_basis"]["R1"]["basis"]
    assert "国卫办医发〔2018〕14 号" in payload["rule_basis"]["R2"]["basis"]
    baseline_text = baseline_path.read_text(encoding="utf-8")
    assert "确定性基线" in baseline_text and "任务 31" in baseline_text


def test_run_gold_matrix_script_passes():
    """一条命令复现：scripts/run_gold_matrix.py 退出码 0 且报告落 reports/。"""
    result = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "run_gold_matrix.py")],
        capture_output=True, text=True, cwd=str(PROJECT_ROOT), encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert REPORT_PATH.is_file() and BASELINE_PATH.is_file()
    payload = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    assert payload["thresholds_passed"] is True
    assert "precision" in payload["metrics"]