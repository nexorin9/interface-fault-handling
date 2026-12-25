"""任务 6：在金标准上跑判定内核 v1，落 reports/gold-matrix.json 与 baseline-vs-model.md。

用法::

    python scripts/run_gold_matrix.py            # 评测 + 落盘 + 门槛自检（不达标退出码 1）

门槛（spec.md §6.2）：precision ≥ 0.90、recall ≥ 0.85、负样本误挂率 ≤ 0.10。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ifh.engine.evaluate import (  # noqa: E402
    evaluate_gold,
    write_baseline_vs_model,
    write_gold_matrix,
)

GOLD_PATH = PROJECT_ROOT / "tests" / "gold" / "cases.jsonl"
REPORT_PATH = PROJECT_ROOT / "reports" / "gold-matrix.json"
BASELINE_PATH = PROJECT_ROOT / "reports" / "baseline-vs-model.md"


def load_gold_cases() -> list[dict]:
    if not GOLD_PATH.is_file():
        raise SystemExit(f"缺金标准夹具：{GOLD_PATH}（先跑 scripts/build_gold_fixture.py）")
    return [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> int:
    cases = load_gold_cases()
    report = evaluate_gold(cases)
    write_gold_matrix(report, REPORT_PATH)
    write_baseline_vs_model(report, BASELINE_PATH)

    m = report.metrics
    line = (
        f"金标准 {m['case_count']} 例 · precision={m['precision']}（≥0.90） · "
        f"recall={m['recall']}（≥0.85） · 负样本误挂率={m['negative_misattachment_rate']}（≤0.10） · "
        f"判定精确比对={m['verdict_accuracy']} · 门槛{'通过' if report.thresholds_passed else '未通过'}"
    )
    print(line)
    print(f"报告：{REPORT_PATH}")
    print(f"对照表：{BASELINE_PATH}")
    return 0 if report.thresholds_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())