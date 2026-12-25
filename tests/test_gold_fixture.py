"""任务 5：金标准夹具自检测试。

校验 tests/gold/cases.jsonl 的规模、负样本构成、字段齐全、标注来源
（人工/真实脱敏，严禁规则生成器产出）以及与 tests/stress/ 的物理分离。
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GOLD_PATH = PROJECT_ROOT / "tests" / "gold" / "cases.jsonl"
STRESS_DIR = PROJECT_ROOT / "tests" / "stress"

REQUIRED_FIELDS = (
    "case_id", "input", "expected_verdict", "expected_basis",
    "is_negative", "expected_cluster_id", "annotator", "source_ref",
)

VERDICT_VOCAB = {
    "归簇", "拒判-无先例", "拒判-字段缺失", "拒绝-非故障",
    "拆分-不同根因", "冲突-口径不一致", "歧义-归属不明",
}

NEGATIVE_EXPECTED_COMPOSITION = {
    # 应判不出 8（无先例 4 + 字段缺失 4）、应拒绝 8、应判错 6、口径冲突 4、归属歧义 4
    "拒判-无先例": 4,
    "拒判-字段缺失": 4,
    "拒绝-非故障": 8,
    "拆分-不同根因": 6,
    "冲突-口径不一致": 4,
    "歧义-归属不明": 4,
}


@pytest.fixture(scope="module")
def cases() -> List[Dict[str, Any]]:
    assert GOLD_PATH.is_file(), "缺金标准夹具 tests/gold/cases.jsonl"
    loaded = [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    return loaded


def test_total_sixty_cases(cases):
    """总条数 60。"""
    assert len(cases) == 60


def test_thirty_negative_at_least_half(cases):
    """负样本 30 例且占比 ≥ 50%。"""
    negatives = [c for c in cases if c["is_negative"] is True]
    assert len(negatives) == 30
    assert len(negatives) / len(cases) >= 0.5
    positives = [c for c in cases if c["expected_verdict"] == "归簇"]
    assert len(positives) == 30


def test_negative_composition_matches_spec(cases):
    """负样本构成与规格逐类对应（应判不出 8 / 应拒绝 8 / 应判错 6 / 口径冲突 4 / 归属歧义 4）。"""
    counter = Counter(c["expected_verdict"] for c in cases if c["is_negative"])
    assert dict(counter) == NEGATIVE_EXPECTED_COMPOSITION


def test_fields_complete(cases):
    """字段固定齐全：case_id / input / expected_verdict / expected_basis / is_negative /
    expected_cluster_id / annotator / source_ref，无缺字段。"""
    for case in cases:
        for field in REQUIRED_FIELDS:
            assert field in case, f"{case.get('case_id')} 缺字段 {field}"
        assert case["expected_verdict"] in VERDICT_VOCAB, case["case_id"]
        assert isinstance(case["is_negative"], bool)
        assert isinstance(case["input"], dict)
        assert "current" in case["input"] and "priors" in case["input"]
        assert isinstance(case["input"]["priors"], list)
        assert case["expected_basis"].strip(), f"{case['case_id']} 缺判定依据"
        # 归簇正例必须给出期望簇号；负例簇号为空（不自动合并）
        if case["expected_verdict"] == "归簇":
            assert case["expected_cluster_id"].strip(), f"{case['case_id']} 归簇例缺簇号"
        else:
            assert case["expected_cluster_id"] == "", f"{case['case_id']} 非归簇例不应有簇号"


def test_case_id_convention(cases):
    """编号规约：GOLD-P01..P30 正例、GOLD-N01..N30 负例，无重号。"""
    ids = [c["case_id"] for c in cases]
    assert len(set(ids)) == 60
    for case in cases:
        prefix = "GOLD-P" if not case["is_negative"] else "GOLD-N"
        assert case["case_id"].startswith(prefix), f"{case['case_id']} 编号与正负不符"


def test_annotation_is_human_not_rule_generated(cases):
    """来源标注为人工（角色占位）或真实脱敏；来源栏不得为规则生成器产出。"""
    for case in cases:
        annotator = case["annotator"]
        assert "双人独立" in annotator or "人工" in annotator, \
            f"{case['case_id']} 标注人栏缺人工标注标记"
        assert "裁定" in annotator, f"{case['case_id']} 缺分歧裁定记录"
        source_ref = case["source_ref"]
        assert source_ref.strip(), f"{case['case_id']} 缺来源"
        assert "生成器" not in source_ref and "generator" not in source_ref.lower(), \
            f"{case['case_id']} 来源疑似规则生成器产出"
        assert "脱敏" in source_ref or "样例表" in source_ref or "工单导出" in source_ref, \
            f"{case['case_id']} 来源未标注脱敏/样例表/工单导出"


def test_current_events_have_locator_fields(cases):
    """每条输入的 current 都带出处定位字段（R1 可点回），字段缺失负例只缺值不缺键。"""
    for case in cases:
        current = case["input"]["current"]
        for key in ("event_time", "interface_code", "error_text", "payload_digest",
                    "source_ref", "source_line"):
            assert key in current, f"{case['case_id']} 的 current 缺键 {key}"


def test_gold_stress_physically_separated(cases):
    """金标准与压力集物理分开：cases.jsonl 只在 tests/gold/；stress 目录不得混入金标准文件。"""
    assert GOLD_PATH.exists()
    if STRESS_DIR.exists():
        for path in STRESS_DIR.rglob("*"):
            assert path.name != "cases.jsonl", f"压力集目录混入金标准文件：{path}"
            assert "gold" not in path.name.lower(), f"压力集目录混入金标准文件：{path}"
    # 全仓库只允许一份 cases.jsonl
    matches = [p for p in PROJECT_ROOT.rglob("cases.jsonl") if ".git" not in p.parts]
    assert matches == [GOLD_PATH], f"cases.jsonl 应唯一：{matches}"


def test_priors_carry_handling_record(cases):
    """先例带处置记录字段（根因/cause_hint/处置人工号/簇号），供判定内核与依据卡使用。"""
    for case in cases:
        for prior in case["input"]["priors"]:
            for key in ("root_cause", "cause_hint", "handled_by", "cluster_id",
                        "interface_code", "raw_error_code", "payload_digest"):
                assert key in prior, f"{case['case_id']} 的先例缺键 {key}"