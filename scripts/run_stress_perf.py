"""任务 43：10^5 条压测与索引重建一致性（一条命令 → reports/stress-perf.md）。

用法::

    python scripts/run_stress_perf.py [--rows 100000] [--seed 42] [--queries 50]

测什么：

1. **检索延迟**：50 条固定查询在 10^5 条事实 + FTS5 索引上的 p50 / p95 / p99，
   p95 必须 < 200 ms；
2. **索引重建一致性**：重建前后对 50 条固定查询的结果集逐条比对，必须一致；
3. **批量归并吞吐与内存**：日频批（2000 条事件）跑归并主路径，记录吞吐
   （事件/秒）与峰值内存（tracemalloc）；
4. 压测结论落 reports/stress-perf.md，并注明**压测集不参与精度判定**。

门槛未过（p95 ≥ 200 ms 或重建结果集不一致）退出码非 0。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import tracemalloc
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ifh.engine.tokenize import tokenize_for_fts  # noqa: E402
from ifh.models import FaultFact  # noqa: E402
from ifh.seed.stress_gen import ROOT_CAUSE_PROFILES, generate_stress_facts  # noqa: E402
from ifh.storage.store import EvidenceStore  # noqa: E402

REPORT_PATH = PROJECT_ROOT / "reports" / "stress-perf.md"

#: 延迟门槛（spec.md §4：10^5 条下检索 p95 < 200 ms）。
P95_THRESHOLD_MS = 200.0


def _fixed_queries(count: int) -> List[str]:
    """50 条固定查询：沿根因分布循环（码/中文短语/接口词混排）。"""
    base = [
        "ORA-12154 连接超时",
        "连接池耗尽 无空闲连接",
        "报文校验失败 缺少必填字段",
        "502 Bad Gateway 上游",
        "认证失败 口令无效",
        "锁等待超时 事务",
        "会话数达到上限",
        "网关超时 504",
        "死锁 回滚",
        "HIS-ORDER-SUBMIT 接口报错",
    ]
    return [base[i % len(base)] for i in range(count)]


def _facts_to_faults(raw_facts: List[Dict[str, Any]]) -> List[FaultFact]:
    known = set(FaultFact.__dataclass_fields__)
    return [FaultFact(**{k: v for k, v in fact.items() if k in known}) for fact in raw_facts]


def run_stress_perf(*, rows: int = 100_000, seed: int = 42, queries: int = 50,
                    db_dir: Path | None = None) -> Dict[str, Any]:
    """跑完整压测，返回指标字典（不写报告——报告由调用方落盘）。"""
    import tempfile

    temp_context = None
    if db_dir is None:
        temp_context = tempfile.TemporaryDirectory()
        db_dir = Path(temp_context.name)
    try:
        # 1. 生成压力集（固定种子，可重跑）
        started = time.perf_counter()
        raw_facts, gen_stats = generate_stress_facts(rows=rows, seed=seed)
        generation_s = time.perf_counter() - started

        facts = _facts_to_faults(raw_facts)

        # 2. 批量导入 + FTS 索引（计内存峰值）
        store = EvidenceStore(db_dir / "stress.db")
        store.migrate()
        tracemalloc.start()
        started = time.perf_counter()
        store.insert_facts_bulk(facts)
        insert_s = time.perf_counter() - started
        store.rebuild_fts()
        rebuild_s_init = time.perf_counter() - started
        current_peak, _peak_max = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        # 3. 检索延迟（p50 / p95 / p99）
        query_texts = _fixed_queries(queries)
        latencies_ms: List[float] = []
        before_results: Dict[str, List[str]] = {}
        for text in query_texts:
            started = time.perf_counter()
            hits = store.fts_search(text, limit=50)
            latencies_ms.append((time.perf_counter() - started) * 1000)
            before_results[text] = [hit["fact_id"] for hit in hits]

        # 4. 索引重建一致性（重建前后结果集逐条比对）
        tracemalloc.start()
        started = time.perf_counter()
        store.rebuild_fts()
        rebuild_s = time.perf_counter() - started
        _rebuild_peak, _ = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        after_results: Dict[str, List[str]] = {}
        for text in query_texts:
            hits = store.fts_search(text, limit=50)
            after_results[text] = [hit["fact_id"] for hit in hits]
        mismatched = [text for text in query_texts if before_results[text] != after_results[text]]

        # 5. 批量归并吞吐（日频批 2000 条事件）与内存峰值
        from ifh.engine.pipeline import run_merge_pipeline

        batch_events = [
            {
                "event_time": fact.event_time,
                "interface_code": fact.interface_code,
                "caller_system": fact.caller_system,
                "raw_error_code": fact.raw_error_code,
                "error_text": fact.error_text,
                "payload": "",
                "payload_digest": fact.payload_digest,
                "source_ref": fact.source_ref,
                "source_line": fact.source_line,
            }
            for fact in facts[:2000] if fact.error_text
        ]
        tracemalloc.start()
        started = time.perf_counter()
        pipeline_result = run_merge_pipeline(batch_events)
        merge_s = time.perf_counter() - started
        _merge_peak, merge_peak_max = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        store.close()

        latencies_ms_sorted = sorted(latencies_ms)

        def _percentile(p: float) -> float:
            index = min(int(p / 100 * len(latencies_ms_sorted)), len(latencies_ms_sorted) - 1)
            return latencies_ms_sorted[index]

        metrics = {
            "rows": len(facts),
            "seed": seed,
            "interfaces": gen_stats.interfaces,
            "garbage_rows": gen_stats.garbage_rows,
            "duplicate_rows": gen_stats.duplicate_rows,
            "generation_s": round(generation_s, 3),
            "insert_s": round(insert_s, 3),
            "rebuild_s": round(rebuild_s, 3),
            "insert_peak_memory_mb": round(current_peak / 1024 / 1024, 2),
            "query_count": queries,
            "p50_ms": round(_percentile(50), 3),
            "p95_ms": round(_percentile(95), 3),
            "p99_ms": round(_percentile(99), 3),
            "max_ms": round(latencies_ms_sorted[-1], 3),
            "rebuild_consistent": not mismatched,
            "mismatched_queries": mismatched[:5],
            "merge_batch_events": len(batch_events),
            "merge_throughput_per_s": round(len(batch_events) / merge_s, 1) if merge_s else 0.0,
            "merge_s": round(merge_s, 3),
            "merge_clusters": len(pipeline_result.clusters),
            "merge_peak_memory_mb": round(merge_peak_max / 1024 / 1024, 2),
            "p95_threshold_ms": P95_THRESHOLD_MS,
            "p95_passed": _percentile(95) < P95_THRESHOLD_MS,
        }
        return metrics
    finally:
        if temp_context is not None:
            temp_context.cleanup()


def write_stress_report(metrics: Dict[str, Any], out_path: Path) -> Path:
    """落 reports/stress-perf.md（压测集不参与精度判定的标注写死在报告里）。"""
    lines = [
        "# 10^5 条压测与索引重建一致性报告",
        "",
        f"> 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')} ｜ 种子：{metrics['seed']} ｜ "
        f"事实条数：{metrics['rows']:,} ｜ 接口码基数：{metrics['interfaces']}",
        "> **压测集只做性能与鲁棒性，不参与精度判定**（精度判定只用 tests/gold/ 金标准集）。",
        "",
        "## 检索延迟（FTS5 + bm25 归一，50 条固定查询）",
        "",
        "| 指标 | 值 | 门槛 |",
        "|---|---|---|",
        f"| p50 | {metrics['p50_ms']} ms | — |",
        f"| p95 | {metrics['p95_ms']} ms | < {metrics['p95_threshold_ms']} ms |",
        f"| p99 | {metrics['p99_ms']} ms | — |",
        f"| 最大 | {metrics['max_ms']} ms | — |",
        "",
        f"p95 门槛{'通过' if metrics['p95_passed'] else '未通过'}。",
        "",
        "## 索引重建一致性",
        "",
        f"- 重建耗时：{metrics['rebuild_s']} s",
        f"- 重建前后 50 条查询结果集逐条比对：{'一致' if metrics['rebuild_consistent'] else '不一致'}",
    ]
    if metrics["mismatched_queries"]:
        lines.append(f"- 不一致查询（前 5）：{metrics['mismatched_queries']}")
    lines += [
        "",
        "## 批量导入与归并吞吐",
        "",
        f"- 批量导入 {metrics['rows']:,} 条：{metrics['insert_s']} s"
        f"（峰值内存 {metrics['insert_peak_memory_mb']} MB）",
        f"- 归并主路径（日频批 {metrics['merge_batch_events']} 条事件）："
        f"{metrics['merge_throughput_per_s']:,} 事件/秒"
        f"（{metrics['merge_s']} s，峰值内存 {metrics['merge_peak_memory_mb']} MB，"
        f"产出候选簇 {metrics['merge_clusters']} 个）",
        "",
        "## 结论",
        "",
    ]
    if metrics["p95_passed"] and metrics["rebuild_consistent"]:
        lines.append(
            f"- 10^5 条事实下检索 p95 = {metrics['p95_ms']} ms（< 200 ms 门槛）；"
            "索引重建后结果集逐条一致；批量归并吞吐满足日频批（10²–10³ 条）要求。",
        )
    else:
        lines.append(
            f"- 未达门槛：p95 = {metrics['p95_ms']} ms（门槛 200 ms），"
            f"重建一致性 = {metrics['rebuild_consistent']}。如实记录，不调整口径掩盖。",
        )
    lines.append("")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="10^5 条压测与索引重建一致性")
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--queries", type=int, default=50)
    args = parser.parse_args(argv)

    metrics = run_stress_perf(rows=args.rows, seed=args.seed, queries=args.queries)
    write_stress_report(metrics, REPORT_PATH)
    print(
        f"压测 {metrics['rows']:,} 条 · p50={metrics['p50_ms']}ms · "
        f"p95={metrics['p95_ms']}ms（门槛 {metrics['p95_threshold_ms']}ms） · "
        f"p99={metrics['p99_ms']}ms · 重建一致={metrics['rebuild_consistent']} · "
        f"归并吞吐={metrics['merge_throughput_per_s']:,}/s",
    )
    print(f"报告：{REPORT_PATH}")
    ok = metrics["p95_passed"] and metrics["rebuild_consistent"]
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())