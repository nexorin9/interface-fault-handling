"""金标准评测：混淆矩阵与三数门槛（任务 6，任务 31 的评测回归在此扩展）。

三数口径（spec.md §6.2）：

- **precision** = TP / (TP + FP)：内核给出归簇的判定里，判对的比例。门槛 ≥ 0.90。
- **recall** = TP / (TP + FN)：应归簇的样例里，被内核正确归簇的比例。门槛 ≥ 0.85
  （放宽理由：跨措辞归并存在语义歧义，产品形态为候选簇 + 人工确认，闸门是设计的一部分）。
- **负样本误挂率** = FP / (FP + TN)：应拒判/拒绝/拆分/冲突/歧义的负样本里，
  被内核错误挂上先例簇的比例。门槛 ≤ 0.10。

TP/FN/FP/TN 以「归簇决策」为单位：期望归簇且内核归到期望簇号＝TP；
期望归簇但内核未归或簇号错＝FN；期望非归簇但内核归了＝FP；期望非归簇且内核未归＝TN。

判定词表逐例精确比对另计 ``verdict_accuracy``（辅助指标，不进三数门槛）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

from ifh.engine.cluster import VERDICT_CLUSTER, Judgement, judge_case

_CST = timezone(timedelta(hours=8))

#: 门槛（spec.md §6.2）。改动须先记 progress.txt（依据 + 理由）。
THRESHOLDS: Dict[str, float] = {
    "precision_min": 0.90,
    "recall_min": 0.85,
    "negative_misattachment_max": 0.10,
}

#: 规则依据对照（R1–R8 → 文号条款），写进报告供逐条核对。
RULE_BASIS: Dict[str, Dict[str, str]] = {
    "R1": {
        "rule": "每条进入依据卡的结论必须可回到原始记录行",
        "basis": "domain/corpus/records/core_systems_18_医疗质量安全核心制度要点18项全文.html · 国卫医发〔2018〕8 号 · 十八、信息安全管理制度（二）第 4 条（溯源性）",
        "kernel_hook": "字段缺失规则：source_ref/source_line 缺失 → 拒判-字段缺失",
    },
    "R2": {
        "rule": "故障须有应急预案与可查处置实例；无先例不套旧结论",
        "basis": "同上 · 十八（二）第 3 条；domain/corpus/prescribing/rx_review_spec_full_医疗机构处方审核规范全文转载.html · 国卫办医发〔2018〕14 号 · 第九条（信息系统故障应急预案）",
        "kernel_hook": "无同接口同标准化码先例 → 拒判-无先例（首次出现 · 无先例）",
    },
    "R3": {
        "rule": "故障事实纳入责任管理与追溯机制",
        "basis": "国卫医发〔2018〕8 号 · 十八（二）第 7 条（责任管理、追溯机制）",
        "kernel_hook": "状态机（任务 44）：缺处置人/确认时间/回执号/依据出处不得推进已闭环",
    },
    "R5": {
        "rule": "跨措辞同一根因归并（经验推断，不可由规则判定）",
        "basis": "经验推断 + 源产品多路融合机制（spec.md §5 R5 行）",
        "kernel_hook": "确定性基线只到同码归簇 + cause_hint 拆分；语义归并交模型（任务 9）+ 人工闸门",
    },
    "R8": {
        "rule": "没采到 ≠ 没发生",
        "basis": "源产品 status 命令纪律（spec.md §5 R8 行）",
        "kernel_hook": "采集中断态由状态灯（任务 51）承接；内核只对已采到事实判定",
    },
}


@dataclass
class EvaluationReport:
    """一次金标准评测的完整结果。"""

    metrics: Dict[str, float]
    confusion: Dict[str, int]
    per_case: List[Dict[str, Any]]
    thresholds_passed: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "generated_at": datetime.now(_CST).isoformat(),
            "kernel": "cluster.judge_case v1（确定性基线：精确码 + 摘要 + 先例处置记录比对）",
            "thresholds": THRESHOLDS,
            "metrics": self.metrics,
            "confusion_matrix": self.confusion,
            "thresholds_passed": self.thresholds_passed,
            "per_case": self.per_case,
            "rule_basis": RULE_BASIS,
            "notes": [
                "tests/gold/ 参与通过判定；tests/stress/ 只作性能与鲁棒性，不参与精度判定。",
                "负样本误挂率＝应拒判却挂了先例的比例（该拒判却挂了先例）。",
                "verdict_accuracy 为判定词表逐例精确比对，辅助指标。",
            ],
        }


def evaluate_gold(cases: Sequence[Mapping[str, Any]]) -> EvaluationReport:
    """在金标准上跑判定内核，产出混淆矩阵与三数。"""
    tp = fp = fn = tn = 0
    verdict_matches = 0
    per_case: List[Dict[str, Any]] = []

    for case in cases:
        case_id = str(case.get("case_id", ""))
        input_payload = case.get("input") or {}
        judgement: Judgement = judge_case(
            case_id,
            input_payload.get("current") or {},
            input_payload.get("priors") or [],
        )
        expected_verdict = case.get("expected_verdict", "")
        expected_cluster = case.get("expected_cluster_id", "")

        verdict_ok = judgement.verdict == expected_verdict
        if verdict_ok:
            verdict_matches += 1

        expect_cluster = expected_verdict == VERDICT_CLUSTER
        did_cluster = judgement.verdict == VERDICT_CLUSTER and judgement.cluster_id == expected_cluster
        # 归簇决策的混淆矩阵口径
        if expect_cluster and did_cluster:
            bucket = "TP"
        elif expect_cluster:
            bucket = "FN"
        elif judgement.verdict == VERDICT_CLUSTER:
            bucket = "FP"
        else:
            bucket = "TN"
        if bucket == "TP":
            tp += 1
        elif bucket == "FN":
            fn += 1
        elif bucket == "FP":
            fp += 1
        else:
            tn += 1

        per_case.append({
            "case_id": case_id,
            "expected_verdict": expected_verdict,
            "actual_verdict": judgement.verdict,
            "verdict_match": verdict_ok,
            "expected_cluster_id": expected_cluster,
            "actual_cluster_id": judgement.cluster_id,
            "cluster_match": (judgement.cluster_id == expected_cluster) if expect_cluster else None,
            "confusion_bucket": bucket,
            "reasons": judgement.reasons,
        })

    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    misattachment = fp / (fp + tn) if (fp + tn) else 0.0
    metrics = {
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "negative_misattachment_rate": round(misattachment, 4),
        "verdict_accuracy": round(verdict_matches / len(cases), 4) if cases else 0.0,
        "case_count": len(cases),
        "verdict_matches": verdict_matches,
    }
    passed = (
        precision >= THRESHOLDS["precision_min"]
        and recall >= THRESHOLDS["recall_min"]
        and misattachment <= THRESHOLDS["negative_misattachment_max"]
    )
    return EvaluationReport(
        metrics=metrics,
        confusion={"TP": tp, "FP": fp, "FN": fn, "TN": tn},
        per_case=per_case,
        thresholds_passed=passed,
    )


def write_gold_matrix(report: EvaluationReport, out_path: Path) -> Path:
    """落 reports/gold-matrix.json（判得对的唯一证据，发布前清理任务不删）。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8",
    )
    return out_path


def write_baseline_vs_model(report: EvaluationReport, out_path: Path) -> Path:
    """落 reports/baseline-vs-model.md 对照表：基线三数已填，模型侧由任务 31 产出。"""
    m = report.metrics
    c = report.confusion
    lines = [
        "# 确定性基线 vs 模型增强 · 金标准对照表",
        "",
        "> 同一样例集（tests/gold/cases.jsonl，60 例）上的三数对比。",
        "> 本文件由任务 6 生成基线列；模型增强列的数字由任务 31 的评测回归产出后填入，",
        "> 填入前不得引用为模型能力。",
        "",
        "| 指标 | 门槛 | 确定性基线 v1 | 模型增强（任务 31 产出） |",
        "|---|---|---|---|",
        f"| precision | ≥ {THRESHOLDS['precision_min']} | {m['precision']} | 由任务 31 评测回归填入 |",
        f"| recall | ≥ {THRESHOLDS['recall_min']} | {m['recall']} | 由任务 31 评测回归填入 |",
        f"| 负样本误挂率 | ≤ {THRESHOLDS['negative_misattachment_max']} | {m['negative_misattachment_rate']} | 由任务 31 评测回归填入 |",
        f"| 判定词表精确比对 | — | {m['verdict_accuracy']}（{m['verdict_matches']}/{m['case_count']}） | 由任务 31 评测回归填入 |",
        "",
        f"混淆矩阵（基线 v1）：TP={c['TP']} FP={c['FP']} FN={c['FN']} TN={c['TN']}，"
        f"门槛{'全部通过' if report.thresholds_passed else '未通过'}。",
        "",
        "## 基线 v1 的判定构成",
        "",
        "- 精确错误码匹配（别名表标准化后同码）＋报文摘要一致性（权威实体＝接口码＋摘要）；",
        "- 先例处置记录比对：root_cause 矛盾 → 口径冲突待人工；cause_hint 不同 → 拆分不自动合并；",
        "- 非故障标记（重试自愈/健康检查/演练/计划内维护）拒判；",
        "- 跨措辞语义归并（R5，经验推断项）不在基线范围，由模型增强层（任务 9）承接。",
        "",
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path