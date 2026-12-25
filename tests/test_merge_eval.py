"""任务 31：评测回归与误判清单测试。

断言组对齐 task.json id 31 的 steps：三数达门槛；误判清单逐条可点回金标准样例；
diff 报告生成；任一指标退化即让测试失败（用合成退化数据验证检测逻辑本身）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ifh.engine.merge_eval import (  # noqa: E402
    EVAL_VERSION,
    STEP_EXTRACT,
    STEP_MERGE,
    STEP_REJECT,
    CaseEval,
    MergeEvalReport,
    _attribute_failure,
    diff_reports,
    run_merge_eval,
)

GOLD_PATH = PROJECT_ROOT / "tests" / "gold" / "cases.jsonl"
REPORTS = PROJECT_ROOT / "reports"
MATRIX_PATH = REPORTS / "gold-matrix.json"
MISJUDGED_PATH = REPORTS / "misjudged.jsonl"
DIFF_PATH = REPORTS / "eval-diff.md"
HISTORY_PATH = REPORTS / "eval-history.jsonl"


@pytest.fixture(scope="module")
def gold_cases() -> list[dict]:
    return [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_merge_eval_meets_thresholds(gold_cases):
    """全栈评测三数达门槛（precision ≥ 0.90、recall ≥ 0.85、误挂率 ≤ 0.10）。"""
    report = run_merge_eval(gold_cases)
    m = report.metrics
    assert m["precision"] >= 0.90, m
    assert m["recall"] >= 0.85, m
    assert m["negative_misattachment_rate"] <= 0.10, m
    assert report.thresholds_passed
    assert report.eval_version == EVAL_VERSION
    # 全栈确定性基线在金设计上零误判（设计目标）
    assert m["misjudged_count"] == 0
    assert report.confusion == {"TP": 30, "FP": 0, "FN": 0, "TN": 30}


def test_misjudged_list_entries_point_back_to_gold(gold_cases):
    """误判清单：每条含 case_id/期望/实际/错在哪一步，case_id 可点回金标准样例。"""
    gold_ids = {case["case_id"] for case in gold_cases}
    report = run_merge_eval(gold_cases)
    misjudged = report.misjudged
    # 当前金标准上无mut判 → 用合成误判验证清单结构与归因词表
    synthetic = MergeEvalReport(cases=[
        CaseEval(case_id="GOLD-P01", expected_verdict="归簇", actual_verdict="拒判-无先例",
                 expected_cluster_id="CL-X", actual_cluster_id="", match=False,
                 failed_step=STEP_MERGE, detail="合成：簇归属错"),
        CaseEval(case_id="GOLD-N09", expected_verdict="拒绝-非故障", actual_verdict="归簇",
                 expected_cluster_id="", actual_cluster_id="CL-Y", match=False,
                 failed_step=STEP_REJECT, detail="合成：应拒未拒"),
    ])
    assert synthetic.misjudged == [c for c in synthetic.cases if not c.match]
    for case in synthetic.misjudged:
        assert case.case_id in gold_ids, "误判清单的 case_id 必须能点回金标准样例"
        assert case.failed_step in (STEP_EXTRACT, STEP_MERGE, STEP_REJECT)
        assert case.detail
    # 真实评测的误判清单（为空时也是合法产物：零误判）
    assert all(case.case_id in gold_ids for case in misjudged)


def test_failure_attribution_covers_three_steps():
    """三步归因：抽取失败/归并错误/拒判错误各有归因路径。"""
    gold = {c["case_id"]: c for c in
            [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]}
    # 抽取步：当前文案为不可解码字节
    extract_case = json.loads(json.dumps(gold["GOLD-P01"]))
    extract_case["input"]["current"]["error_text"] = b"\xff\xfe\x89\x20"
    report = run_merge_eval([extract_case])
    # 乱码文案抽取失败 → 判定与期望不符时归因到抽取步（或拒判，取决于内核行为）
    assert report.cases[0].extraction_ok is False

    # 拒判步与归并步的归因函数行为
    from ifh.engine.cluster import judge_case

    j_reject = judge_case("x", gold["GOLD-N09"]["input"]["current"], gold["GOLD-N09"]["input"]["priors"])
    step, _ = _attribute_failure(gold["GOLD-N09"], j_reject, True)
    assert step == STEP_REJECT  # 拒判类判定错 → 拒判步

    j_merge = judge_case("y", gold["GOLD-P02"]["input"]["current"], gold["GOLD-P02"]["input"]["priors"])
    broken_case = dict(gold["GOLD-P02"])
    broken_case["expected_verdict"] = "拆分-不同根因"  # 制造归并误判
    step2, _ = _attribute_failure(broken_case, j_merge, True)
    assert step2 == STEP_MERGE


def test_diff_detects_regression(gold_cases):
    """diff 报告：指标退化与样例退化都能检出（退化项必须写进 progress.txt 的检测基础）。"""
    report = run_merge_eval(gold_cases)
    # 合成一个更差的上一版 → 当前版应显示改善
    worse_previous = {
        "metrics": {"precision": 0.5, "recall": 0.4, "negative_misattachment_rate": 0.5},
        "per_case": [{"case_id": "GOLD-P01", "match": False, "actual_verdict": "拒判-无先例"}],
    }
    diff = diff_reports(worse_previous, report)
    assert diff["has_previous"] is True
    assert any("precision" in item for item in diff["improved"])
    assert not diff["regressed"]

    # 合成一个更好的上一版 → 当前版应显示退化
    better_previous = {
        "metrics": {"precision": 1.0, "recall": 1.0, "negative_misattachment_rate": 0.0},
        "per_case": [{"case_id": "GOLD-P01", "match": True, "actual_verdict": "归簇"}],
    }
    broken_report = MergeEvalReport(cases=[
        CaseEval(case_id="GOLD-P01", expected_verdict="归簇", actual_verdict="拒判-无先例",
                 expected_cluster_id="CL-X", actual_cluster_id="", match=False,
                 failed_step=STEP_MERGE, detail="合成退化"),
    ], metrics={"precision": 0.9, "recall": 0.9, "negative_misattachment_rate": 0.1})
    diff2 = diff_reports(better_previous, broken_report)
    assert diff2["regressed"], "指标/样例退化必须被检出"


def test_run_merge_eval_script_and_artifacts():
    """一条命令复现：脚本退出码 0，四份产物落 reports/ 且历史只增。"""
    history_before = 0
    if HISTORY_PATH.is_file():
        history_before = len(HISTORY_PATH.read_text(encoding="utf-8").splitlines())
    result = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "run_merge_eval.py")],
        capture_output=True, text=True, cwd=str(PROJECT_ROOT), encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr

    matrix = json.loads(MATRIX_PATH.read_text(encoding="utf-8"))
    assert matrix["eval_version"] == EVAL_VERSION
    assert matrix["metrics"]["precision"] >= 0.90
    assert len(matrix["per_case"]) == 60

    # 误判清单：零误判时为空文件（合法产物），有误判时逐条可点回
    misjudged_lines = [line for line in MISJUDGED_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    gold_ids = {json.loads(line)["case_id"] for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line.strip()}
    for line in misjudged_lines:
        row = json.loads(line)
        assert row["case_id"] in gold_ids
        assert row["failed_step"] in (STEP_EXTRACT, STEP_MERGE, STEP_REJECT)

    diff_text = DIFF_PATH.read_text(encoding="utf-8")
    assert "eval_version" in diff_text

    history_after = len(HISTORY_PATH.read_text(encoding="utf-8").splitlines())
    assert history_after == history_before + 1, "评测历史只增"