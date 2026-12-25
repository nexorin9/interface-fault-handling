"""任务 27：负样本回流通道测试。

断言组对齐 task.json id 27 的 steps：回流不直接改写 cases.jsonl；复核入集后
总数增加 1 条且负样本占比同步更新；独立复核纪律；台账留痕。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ifh.engine.override import OverrideRecord
from ifh.seed.feedback import (
    FEEDBACK_VERDICT_MAP,
    FeedbackError,
    NegativeFeedbackQueue,
    ReviewStatus,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REAL_GOLD = PROJECT_ROOT / "tests" / "gold"


def _override(reason_category: str = "错误归并", overridden_by: str = "E1001") -> OverrideRecord:
    return OverrideRecord(
        override_id="ovr-test-0001",
        kind="推翻",
        fact_ids=("fact-0001",),
        original_cluster_id="lex-resource_wait-0",
        target_cluster_id="",
        reason_category=reason_category,
        reason_text="这条被错误归并了",
        overridden_by=overridden_by,
        created_at="2026-12-12T09:00:00+08:00",
    )


@pytest.fixture()
def gold_root(tmp_path: Path) -> Path:
    """把真实金标准复制到临时目录：回流测试绝不改写仓库里的 cases.jsonl。"""
    root = tmp_path / "gold"
    (root / "incoming").mkdir(parents=True)
    shutil.copy(REAL_GOLD / "cases.jsonl", root / "cases.jsonl")
    return root


def _load_cases(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_submit_does_not_rewrite_gold(gold_root: Path):
    """回流不直接改写 cases.jsonl：提交只进待复核队列与台账。"""
    before = (gold_root / "cases.jsonl").read_bytes()
    queue = NegativeFeedbackQueue(gold_root)
    case = queue.submit_from_override(_override(), [{"summary": "连接超时被误并"}],
                                      at="2026-12-12T10:00:00+08:00")
    assert case.review_status == ReviewStatus.PENDING.value
    assert queue.pending_path.is_file()
    assert queue.ledger_path.is_file()
    assert (gold_root / "cases.jsonl").read_bytes() == before, "提交不得改写金标准集"
    # 理由类别 → 期望判定映射
    assert FEEDBACK_VERDICT_MAP[case.reason_category] == case.expected_verdict == "拆分-不同根因"


def test_review_transition_and_independence(gold_root: Path):
    """复核流转：待复核 → 已入集 / 已驳回；独立复核（复核人 ≠ 推翻人）。"""
    queue = NegativeFeedbackQueue(gold_root)
    case = queue.submit_from_override(_override(), [{"summary": "s"}], at="2026-12-12T10:00:00+08:00")

    # 复核人即推翻人 → 拒
    with pytest.raises(FeedbackError):
        queue.review(case.case_id, accept=True, reviewed_by="E1001")
    # 非工号 → 拒
    with pytest.raises(FeedbackError):
        queue.review(case.case_id, accept=True, reviewed_by="张三")

    accepted = queue.review(case.case_id, accept=True, reviewed_by="E2002",
                            at="2026-12-13T09:00:00+08:00")
    assert accepted.review_status == ReviewStatus.ACCEPTED.value
    assert accepted.reviewed_by == "E2002"

    # 已复核的不能再复核
    with pytest.raises(FeedbackError):
        queue.review(case.case_id, accept=False, reviewed_by="E2003")

    # 驳回路径
    case2 = queue.submit_from_override(
        OverrideRecord(**{**_override().to_dict(), "override_id": "ovr-test-0002"}),
        [{"summary": "s2"}], at="2026-12-12T11:00:00+08:00",
    )
    rejected = queue.review(case2.case_id, accept=False, reviewed_by="E2003")
    assert rejected.review_status == ReviewStatus.REJECTED.value


def test_merge_increments_total_and_negative_ratio(gold_root: Path):
    """复核入集后并入：总数 +1、负样本 +1、占比同步更新；已驳回的不并入。"""
    queue = NegativeFeedbackQueue(gold_root)
    cases_path = gold_root / "cases.jsonl"
    before = _load_cases(cases_path)
    assert len(before) == 60

    accepted = queue.submit_from_override(_override("错误归并", "E1001"),
                                          [{"summary": "误并样例"}], at="2026-12-12T10:00:00+08:00")
    queue.review(accepted.case_id, accept=True, reviewed_by="E2002")

    rejected = queue.submit_from_override(
        OverrideRecord(**{**_override("无关", "E1002").to_dict(), "override_id": "ovr-test-0003"}),
        [{"summary": "误报样例"}], at="2026-12-12T11:00:00+08:00")
    queue.review(rejected.case_id, accept=False, reviewed_by="E2003")

    result = queue.merge_accepted(at="2026-12-14T09:00:00+08:00")
    assert result["merged_count"] == 1, "已驳回的不并入"
    assert result["total_before"] == 60 and result["total_after"] == 61
    assert result["negative_before"] == 30 and result["negative_after"] == 31
    assert result["negative_ratio_before"] == 0.5
    assert result["negative_ratio_after"] == pytest.approx(31 / 61, abs=1e-4)

    after = _load_cases(cases_path)
    assert len(after) == 61
    new_case = after[-1]
    assert new_case["case_id"].startswith("GOLD-FB-")
    assert new_case["is_negative"] is True
    assert new_case["expected_verdict"] == "拆分-不同根因"
    assert "E1001" in new_case["annotator"] and "E2002" in new_case["annotator"]
    assert "回流" in new_case["source_ref"]
    assert new_case["expected_basis"]  # 依据可复核

    # 重复并入不产生重复事实
    again = queue.merge_accepted()
    assert again["merged_count"] == 0
    assert len(_load_cases(cases_path)) == 61


def test_ledger_keeps_full_trail(gold_root: Path):
    """回流台账留痕：提交待复核 → 已入集 → 已并入金标准 全程可查（只增）。"""
    queue = NegativeFeedbackQueue(gold_root)
    case = queue.submit_from_override(_override(), [{"summary": "s"}], at="2026-12-12T10:00:00+08:00")
    queue.review(case.case_id, accept=True, reviewed_by="E2002")
    queue.merge_accepted()

    ledger_rows = _load_cases(queue.ledger_path)
    events = [row["ledger_event"] for row in ledger_rows if row["case_id"] == case.case_id]
    assert events == ["提交待复核", "已入集", "已并入金标准"]
    # 台账只增：行数不少于状态流转数
    assert len(ledger_rows) >= 3


def test_pending_and_merged_states_visible_in_stats(gold_root: Path):
    """队列状态可统计：待复核/已入集/已驳回/已并入分列。"""
    queue = NegativeFeedbackQueue(gold_root)
    c1 = queue.submit_from_override(_override(), [{"summary": "a"}], at="2026-12-12T10:00:00+08:00")
    c2 = queue.submit_from_override(
        OverrideRecord(**{**_override("无关", "E1004").to_dict(), "override_id": "ovr-x"}),
        [{"summary": "b"}], at="2026-12-12T11:00:00+08:00")
    queue.review(c1.case_id, accept=True, reviewed_by="E2002")
    queue.review(c2.case_id, accept=False, reviewed_by="E2003")
    queue.merge_accepted()

    stats = queue.stats()
    assert stats["total"] == 2
    assert stats["by_status"].get(ReviewStatus.MERGED.value) == 1
    assert stats["by_status"].get(ReviewStatus.REJECTED.value) == 1