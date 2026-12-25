"""任务 31：抽取与归并评测回归（一条命令：评测 → 误判清单 → diff → 历史留痕）。

用法::

    python scripts/run_merge_eval.py    # 门槛未过或有退化时退出码非 0

产出：reports/gold-matrix.json（三数 + 逐例归因）、reports/misjudged.jsonl、
reports/eval-diff.md、reports/eval-history.jsonl（只增）。上一版 gold-matrix
先备份为 reports/gold-matrix.prev.json 再覆盖，供 diff 比对。
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ifh.engine.merge_eval import (  # noqa: E402
    append_history,
    diff_reports,
    run_merge_eval,
    write_diff_markdown,
    write_misjudged,
)

GOLD_PATH = PROJECT_ROOT / "tests" / "gold" / "cases.jsonl"
REPORTS = PROJECT_ROOT / "reports"
MATRIX_PATH = REPORTS / "gold-matrix.json"
PREV_PATH = REPORTS / "gold-matrix.prev.json"
MISJUDGED_PATH = REPORTS / "misjudged.jsonl"
DIFF_PATH = REPORTS / "eval-diff.md"
HISTORY_PATH = REPORTS / "eval-history.jsonl"


def load_gold_cases() -> list[dict]:
    if not GOLD_PATH.is_file():
        raise SystemExit(f"缺金标准夹具：{GOLD_PATH}")
    return [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> int:
    cases = load_gold_cases()

    previous = None
    if MATRIX_PATH.is_file():
        try:
            previous = json.loads(MATRIX_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            previous = None

    report = run_merge_eval(cases)
    diff = diff_reports(previous, report)

    # 上一版备份 → 覆盖落盘 → 误判清单 → diff → 历史留痕
    if MATRIX_PATH.is_file():
        shutil.copy(MATRIX_PATH, PREV_PATH)
    MATRIX_PATH.parent.mkdir(parents=True, exist_ok=True)
    MATRIX_PATH.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    write_misjudged(report, MISJUDGED_PATH)
    write_diff_markdown(diff, report, DIFF_PATH)
    append_history(report, HISTORY_PATH)

    m = report.metrics
    line = (
        f"全栈评测 {m['case_count']} 例 · precision={m['precision']}（≥0.90） · "
        f"recall={m['recall']}（≥0.85） · 误挂率={m['negative_misattachment_rate']}（≤0.10） · "
        f"误判 {m['misjudged_count']} 条 · 门槛{'通过' if report.thresholds_passed else '未通过'}"
    )
    print(line)
    if diff.get("regressed"):
        print("退化项（必须写进 progress.txt）：")
        for item in diff["regressed"]:
            print(f"  - {item}")
    print(f"报告：{MATRIX_PATH}\n误判清单：{MISJUDGED_PATH}\ndiff：{DIFF_PATH}\n历史：{HISTORY_PATH}")

    ok = report.thresholds_passed and not diff.get("regressed")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())