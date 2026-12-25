"""任务 41：检索召回基线对拍测试。

断言组对齐 task.json id 41 的 steps：固定 30 条查询覆盖四类；三种配置在同一
先例集上跑出命中率与平均名次；报告落固定路径且可重跑（确定性）；融合不优于
BM25-only 时报告如实记录（不调整口径掩盖）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ifh.engine.recall_baseline import (  # noqa: E402
    ALL_KNOWN_CODES,
    CONFIGURATIONS,
    CONFIG_BM25,
    CONFIG_BM25_ENTITY,
    CONFIG_FUSION,
    QUERIES,
    QuerySpec,
    build_corpus,
    run_baseline,
    write_recall_report,
)

REPORT_PATH = PROJECT_ROOT / "reports" / "recall-baseline.md"


def test_thirty_queries_cover_four_types():
    """固定 30 条查询，覆盖精确码/同义表述/跨接口/泛化描述四类。"""
    assert len(QUERIES) == 30
    types = {spec.query_type for spec in QUERIES}
    assert types == {"精确码", "同义表述", "跨接口", "泛化描述"}
    counts = {t: sum(1 for s in QUERIES if s.query_type == t) for t in types}
    assert counts == {"精确码": 6, "同义表述": 9, "跨接口": 6, "泛化描述": 9}
    # 每条查询带人工标注的期望口径
    for spec in QUERIES:
        assert spec.codes or spec.interfaces or spec.text_any
        assert spec.query_id.startswith("Q")


def test_corpus_built_from_gold_priors():
    """先例集来自金标准历史先例（去重后非空，覆盖多接口多码）。"""
    corpus = build_corpus()
    assert len(corpus) >= 20
    interfaces = {f.interface_code for f in corpus}
    assert {"HIS-ORDER-SUBMIT", "LIS-REPORT-QUERY", "EMR-DOC-SUBMIT"} <= interfaces
    codes = {f.normalized_error_code for f in corpus}
    assert "CONN_TIMEOUT" in codes and "INVALID_CREDENTIAL" in codes
    # fact_id 唯一
    assert len({f.fact_id for f in corpus}) == len(corpus)


def test_three_configurations_run_on_same_corpus():
    """三种配置在同一先例集上跑出命中率与平均名次（指标自洽）。"""
    corpus = build_corpus()
    results = run_baseline(corpus)
    assert set(results) == set(CONFIGURATIONS)
    for configuration in CONFIGURATIONS:
        metrics = results[configuration]
        assert 0.0 <= metrics.hit_rate <= 1.0
        assert metrics.hits == sum(1 for row in metrics.per_query if row["hit"])
        assert len(metrics.per_query) == 30
        if metrics.hits:
            assert metrics.avg_rank_of_first_hit >= 1.0
            assert 0.0 < metrics.mrr <= 1.0


def test_baseline_is_deterministic_and_rerunnable():
    """基线可重跑且结果一致（确定性：无随机、无时钟参与排序分）。"""
    corpus = build_corpus()
    first = run_baseline(corpus)
    second = run_baseline(corpus)
    for configuration in CONFIGURATIONS:
        assert first[configuration].hit_rate == second[configuration].hit_rate
        assert first[configuration].mrr == second[configuration].mrr
        assert [row["top_fact_ids"] for row in first[configuration].per_query] == \
               [row["top_fact_ids"] for row in second[configuration].per_query]


def test_report_written_to_fixed_path(tmp_path):
    """报告落固定路径：三配置对比表 + 逐查询明细 + 如实结论。"""
    corpus = build_corpus()
    results = run_baseline(corpus)
    out = write_recall_report(results, tmp_path / "recall-baseline.md", corpus_size=len(corpus))
    text = out.read_text(encoding="utf-8")
    assert CONFIG_BM25 in text and CONFIG_BM25_ENTITY in text and CONFIG_FUSION in text
    assert "命中率" in text and "MRR" in text
    for spec in QUERIES:
        assert spec.query_id in text
    assert "如实记录" in text
    # 语义替身口径如实标注
    assert "local_tf" in text and "未实连" in text


def test_fusion_not_better_than_bm25_is_recorded_honestly(tmp_path):
    """若三路融合不优于 BM25-only，报告如实记录差异（不调整口径掩盖）。"""
    corpus = build_corpus()
    results = run_baseline(corpus)
    fusion_rate = results[CONFIG_FUSION].hit_rate
    bm25_rate = results[CONFIG_BM25].hit_rate
    out = write_recall_report(results, tmp_path / "recall-baseline.md", corpus_size=len(corpus))
    conclusion = out.read_text(encoding="utf-8").split("## 结论")[1]
    if fusion_rate <= bm25_rate:
        # 不优/持平时必须如实写明，不得声称更准
        assert "不优于" in conclusion or "持平" in conclusion
        assert "优于 BM25-only" not in conclusion
    else:
        assert "优于" in conclusion


def test_run_recall_baseline_script(tmp_path):
    """一条命令复现：脚本退出码 0 且报告落 reports/ 固定路径。"""
    result = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "run_recall_baseline.py")],
        capture_output=True, text=True, cwd=str(PROJECT_ROOT), encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert REPORT_PATH.is_file()
    text = REPORT_PATH.read_text(encoding="utf-8")
    assert "bm25-only" in text and "three-way-fusion" in text
    assert "Q30" in text