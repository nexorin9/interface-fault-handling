"""抽取与归并评测回归（任务 31）：每次改动都能回答「好了还是差了、差在哪个规则上」。

在金标准（tests/gold/）上跑**确定性全栈**（清洗 → 单遍抽取 → 归并判定），落：

- ``reports/gold-matrix.json``：三数（precision / recall / 负样本误挂率）+ 逐例明细
  （与任务 6 同口径，另加 ``eval_version`` 与 ``failed_step`` 归因）；
- ``reports/misjudged.jsonl``：误判清单，每条含 case_id / 期望 / 实际 / 错在哪一步
  （抽取 / 归并 / 拒判），可逐条点回金标准样例；
- ``reports/eval-diff.md``：与上一版结果对比的 diff 报告（改善与退化的规则）；
- ``reports/eval-history.jsonl``：历次评测追加留痕（只增）。

门槛（spec.md §6.2，依据与理由同任务 6）：precision ≥ 0.90、recall ≥ 0.85、
负样本误挂率 ≤ 0.10；**任一指标相对上一版退化即让测试失败**。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ifh.engine.clean import clean_error_text
from ifh.engine.cluster import (
    VERDICT_CLUSTER,
    VERDICT_CONFLICT,
    VERDICT_FIELD_MISSING,
    VERDICT_NO_PRECEDENT,
    VERDICT_NOT_FAULT,
    VERDICT_AMBIGUOUS,
    VERDICT_SPLIT,
    Judgement,
    judge_case,
)
from ifh.engine.evaluate import RULE_BASIS, THRESHOLDS

_CST = timezone(timedelta(hours=8))

#: 评测版本：2 = 任务 31 起带三步归因（抽取/归并/拒判）的全栈评测。
EVAL_VERSION = 2

#: 失败步骤归因词表。
STEP_EXTRACT = "抽取"
STEP_MERGE = "归并"
STEP_REJECT = "拒判"

#: 拒判类判定（错在这里归「拒判」步）。
REJECT_VERDICTS = frozenset((VERDICT_NO_PRECEDENT, VERDICT_FIELD_MISSING, VERDICT_NOT_FAULT))


def _now() -> str:
    return datetime.now(_CST).isoformat()


@dataclass
class CaseEval:
    """一条金标准样例的全栈评测结果。"""

    case_id: str
    expected_verdict: str
    actual_verdict: str
    expected_cluster_id: str
    actual_cluster_id: str
    match: bool
    failed_step: str = ""
    detail: str = ""
    extraction_ok: bool = True
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "expected_verdict": self.expected_verdict,
            "actual_verdict": self.actual_verdict,
            "expected_cluster_id": self.expected_cluster_id,
            "actual_cluster_id": self.actual_cluster_id,
            "match": self.match,
            "failed_step": self.failed_step,
            "detail": self.detail,
            "extraction_ok": self.extraction_ok,
            "reasons": list(self.reasons),
        }


@dataclass
class MergeEvalReport:
    """一次全栈评测的完整结果。"""

    eval_version: int = EVAL_VERSION
    generated_at: str = field(default_factory=_now)
    metrics: Dict[str, Any] = field(default_factory=dict)
    confusion: Dict[str, int] = field(default_factory=dict)
    cases: List[CaseEval] = field(default_factory=list)
    thresholds_passed: bool = False

    @property
    def misjudged(self) -> List[CaseEval]:
        return [case for case in self.cases if not case.match]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "eval_version": self.eval_version,
            "kernel": "全栈确定性基线：清洗 → 单遍抽取 → 归并判定（judge_case v1）",
            "thresholds": THRESHOLDS,
            "metrics": self.metrics,
            "confusion_matrix": self.confusion,
            "thresholds_passed": self.thresholds_passed,
            "per_case": [case.to_dict() for case in self.cases],
            "misjudged_count": len(self.misjudged),
            "rule_basis": RULE_BASIS,
            "notes": [
                "tests/gold/ 参与通过判定；tests/stress/ 与 tests/boundary/ 不参与精度判定。",
                "failed_step 归因：抽取（清洗/标准化失败）/ 归并（簇归属错）/ 拒判（应拒未拒或不应拒而拒）。",
            ],
        }


def _attribute_failure(case: Mapping[str, Any], judgement: Judgement,
                       extraction_ok: bool) -> tuple[str, str]:
    """误判归因：错在哪一步（抽取 / 归并 / 拒判）。"""
    expected = str(case.get("expected_verdict", ""))
    actual = judgement.verdict
    if not extraction_ok:
        return STEP_EXTRACT, "当前事件文案清洗/标准化失败（乱码或空文案），抽取步即不可用"
    if actual in REJECT_VERDICTS or expected in REJECT_VERDICTS:
        side = "应拒判但给出了归簇/拆分" if expected in REJECT_VERDICTS else "不应拒判却拒了"
        return STEP_REJECT, f"{side}：期望 {expected}，实际 {actual}"
    return STEP_MERGE, f"簇归属/拆分歧义：期望 {expected}（{case.get('expected_cluster_id', '')}），实际 {actual}（{judgement.cluster_id}）"


def run_merge_eval(cases: Sequence[Mapping[str, Any]]) -> MergeEvalReport:
    """在金标准上跑全栈确定性评测，产出三数 + 误判归因。"""
    report = MergeEvalReport()
    tp = fp = fn = tn = 0

    for case in cases:
        case_id = str(case.get("case_id", ""))
        input_payload = case.get("input") or {}
        current = input_payload.get("current") or {}
        priors = input_payload.get("priors") or []

        # 抽取步体检：当前事件文案能否清洗/标准化（不阻断，只归因）
        extraction_ok = True
        raw_text = current.get("error_text")
        if isinstance(raw_text, (bytes, bytearray)):
            clean = clean_error_text(bytes(raw_text))
        else:
            clean = clean_error_text(str(raw_text or ""))
        if clean.unparseable:
            extraction_ok = False

        judgement = judge_case(case_id, current, priors)
        expected_verdict = str(case.get("expected_verdict", ""))
        expected_cluster = str(case.get("expected_cluster_id", ""))
        match = (judgement.verdict == expected_verdict
                 and (expected_verdict != VERDICT_CLUSTER or judgement.cluster_id == expected_cluster))

        if expected_verdict == VERDICT_CLUSTER:
            if match:
                tp += 1
            else:
                fn += 1
        else:
            if judgement.verdict == VERDICT_CLUSTER:
                fp += 1
            else:
                tn += 1

        failed_step, detail = ("", "")
        if not match:
            failed_step, detail = _attribute_failure(case, judgement, extraction_ok)

        report.cases.append(
            CaseEval(
                case_id=case_id,
                expected_verdict=expected_verdict,
                actual_verdict=judgement.verdict,
                expected_cluster_id=expected_cluster,
                actual_cluster_id=judgement.cluster_id,
                match=match,
                failed_step=failed_step,
                detail=detail,
                extraction_ok=extraction_ok,
                reasons=judgement.reasons,
            ),
        )

    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    misattachment = fp / (fp + tn) if (fp + tn) else 0.0
    report.metrics = {
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "negative_misattachment_rate": round(misattachment, 4),
        "verdict_accuracy": round(sum(1 for c in report.cases if c.match) / len(cases), 4) if cases else 0.0,
        "case_count": len(cases),
        "misjudged_count": len(report.misjudged),
    }
    report.confusion = {"TP": tp, "FP": fp, "FN": fn, "TN": tn}
    report.thresholds_passed = (
        precision >= THRESHOLDS["precision_min"]
        and recall >= THRESHOLDS["recall_min"]
        and misattachment <= THRESHOLDS["negative_misattachment_max"]
    )
    return report


def diff_reports(previous: Optional[Mapping[str, Any]], current: MergeEvalReport) -> Dict[str, Any]:
    """与上一版结果对比：改善与退化的规则/样例（退化项必须写进 progress.txt）。"""
    diff: Dict[str, Any] = {"has_previous": previous is not None, "improved": [], "regressed": []}
    if not previous:
        return diff

    prev_metrics = previous.get("metrics", {})
    for name in ("precision", "recall", "negative_misattachment_rate"):
        prev_value = prev_metrics.get(name)
        curr_value = current.metrics.get(name)
        if prev_value is None or curr_value is None:
            continue
        if name == "negative_misattachment_rate":
            if curr_value < prev_value:
                diff["improved"].append(f"{name}: {prev_value} → {curr_value}")
            elif curr_value > prev_value:
                diff["regressed"].append(f"{name}: {prev_value} → {curr_value}")
        else:
            if curr_value > prev_value:
                diff["improved"].append(f"{name}: {prev_value} → {curr_value}")
            elif curr_value < prev_value:
                diff["regressed"].append(f"{name}: {prev_value} → {curr_value}")

    prev_by_id = {row.get("case_id"): row for row in previous.get("per_case", [])}
    for case in current.cases:
        prev_row = prev_by_id.get(case.case_id)
        if prev_row is None:
            continue
        if not prev_row.get("match") and case.match:
            diff["improved"].append(f"样例 {case.case_id}：{prev_row.get('actual_verdict')} → {case.actual_verdict}（修正）")
        elif prev_row.get("match") and not case.match:
            diff["regressed"].append(
                f"样例 {case.case_id}：{case.actual_verdict}（期望 {case.expected_verdict}），错在{case.failed_step}步",
            )
    return diff


def write_diff_markdown(diff: Mapping[str, Any], report: MergeEvalReport, path: Path) -> Path:
    """落 reports/eval-diff.md：改善与退化逐条列出。"""
    lines = [
        f"# 抽取与归并评测 diff 报告（eval_version={report.eval_version}）",
        "",
        f"- 生成时间：{report.generated_at}",
        f"- 三数：precision={report.metrics['precision']} recall={report.metrics['recall']} "
        f"误挂率={report.metrics['negative_misattachment_rate']} "
        f"门槛{'通过' if report.thresholds_passed else '未通过'}",
        f"- 误判数：{report.metrics['misjudged_count']}",
        "",
    ]
    if not diff.get("has_previous"):
        lines += ["无上一版结果可比对（首次评测）。", ""]
    else:
        lines += ["## 改善", ""]
        lines += [f"- {item}" for item in diff.get("improved", [])] or ["-（无）"]
        lines += ["", "## 退化", ""]
        lines += [f"- {item}" for item in diff.get("regressed", [])] or ["-（无）"]
        lines += ["", "> 退化项必须写进 round 根 progress.txt（任务 31 纪律）。", ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_misjudged(report: MergeEvalReport, path: Path) -> Path:
    """落 reports/misjudged.jsonl：每条含 case_id/期望/实际/错在哪一步。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for case in report.misjudged:
            handle.write(json.dumps({
                "case_id": case.case_id,
                "expected_verdict": case.expected_verdict,
                "actual_verdict": case.actual_verdict,
                "expected_cluster_id": case.expected_cluster_id,
                "actual_cluster_id": case.actual_cluster_id,
                "failed_step": case.failed_step,
                "detail": case.detail,
                "reasons": case.reasons,
            }, ensure_ascii=False) + "\n")
    return path


def append_history(report: MergeEvalReport, path: Path) -> None:
    """评测历史只增追加（跨轮对比用）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "generated_at": report.generated_at,
        "eval_version": report.eval_version,
        "metrics": report.metrics,
        "confusion_matrix": report.confusion,
        "thresholds_passed": report.thresholds_passed,
        "misjudged_count": report.metrics["misjudged_count"],
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")