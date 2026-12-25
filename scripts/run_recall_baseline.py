"""任务 41：检索召回基线对拍（一条命令：30 查询 × 3 配置 → reports/recall-baseline.md）。

用法::

    python scripts/run_recall_baseline.py

基线脚本可重跑且结果写入固定路径 reports/recall-baseline.md（确定性：
FTS5 bm25 与 local_tf 语义替身均无随机性、无时钟参与）。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ifh.engine.recall_baseline import (  # noqa: E402
    CONFIGURATIONS,
    QUERIES,
    build_corpus,
    run_baseline,
    write_recall_report,
)

REPORT_PATH = PROJECT_ROOT / "reports" / "recall-baseline.md"


def main() -> int:
    corpus = build_corpus()
    results = run_baseline(corpus)
    write_recall_report(results, REPORT_PATH, corpus_size=len(corpus))

    print(f"先例集 {len(corpus)} 条 × 查询 {len(QUERIES)} 条 × 配置 {len(CONFIGURATIONS)} 种")
    for configuration in CONFIGURATIONS:
        metrics = results[configuration]
        print(
            f"  {configuration:<18} 命中率 {metrics.hit_rate:.2%} · "
            f"首中平均名次 {metrics.avg_rank_of_first_hit} · MRR {metrics.mrr}",
        )
    print(f"报告：{REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())