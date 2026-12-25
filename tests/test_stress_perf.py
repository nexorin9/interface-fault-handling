"""任务 43：10^5 条压测与索引重建一致性测试。

pytest 内跑缩减规模（2000 条）验证同一代码路径与门槛；完整 10^5 数字由
``scripts/run_stress_perf.py`` 落 reports/stress-perf.md（证据见该报告与
logs/task43-stress-perf.log）。生成器确定性/参数化/断网降级各有断言。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ifh.seed.stress_gen import (  # noqa: E402
    generate_stress_facts,
    load_stress_facts,
    write_stress_files,
)


def _load_perf_module():
    """scripts/ 不是包，用文件路径装载压测模块（与骨架测试同法）。"""
    path = PROJECT_ROOT / "scripts" / "run_stress_perf.py"
    spec = importlib.util.spec_from_file_location("run_stress_perf", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_perf = _load_perf_module()
run_stress_perf = _perf.run_stress_perf
write_stress_report = _perf.write_stress_report

REPORT_PATH = PROJECT_ROOT / "reports" / "stress-perf.md"


# ---------------------------------------------------------------- 生成器


def test_generator_deterministic_same_seed(tmp_path):
    """固定种子：同 seed 重跑得到逐字节相同的输出（sha256 核对）。"""
    facts_a, stats_a = generate_stress_facts(rows=500, seed=42)
    facts_b, stats_b = generate_stress_facts(rows=500, seed=42)
    assert facts_a == facts_b
    assert stats_a.to_dict() | {"sha256_jsonl": "", "sha256_csv": ""} == \
           stats_b.to_dict() | {"sha256_jsonl": "", "sha256_csv": ""}

    written_a = write_stress_files(facts_a, tmp_path / "a", stats=stats_a)
    written_b = write_stress_files(facts_b, tmp_path / "b", stats=stats_b)
    assert written_a.sha256_jsonl == written_b.sha256_jsonl
    assert written_a.sha256_csv == written_b.sha256_csv


def test_generator_different_seeds_differ(tmp_path):
    """不同种子输出不同（伪随机分布真的在变）。"""
    facts_a, _ = generate_stress_facts(rows=300, seed=1)
    facts_b, _ = generate_stress_facts(rows=300, seed=2)
    assert facts_a != facts_b


def test_generator_parameters_take_effect():
    """参数化：条数 / 接口码基数 / 乱码率 / 重复率都生效。"""
    facts, stats = generate_stress_facts(
        rows=1000, seed=42, interface_base=5, garbage_rate=0.05, duplicate_rate=0.1,
    )
    assert stats.rows == 1000
    assert stats.interfaces == 5
    interfaces = {f["interface_code"] for f in facts}
    assert len(interfaces) <= 5
    garbage = [f for f in facts if f["parse_status"] == "不可解析"]
    assert garbage, "乱码率应产生不可解析行（行保留不丢弃）"
    assert all(f["error_text"] == "" for f in garbage)
    # 重复行：同摘要同刻、fact_id 不同
    dup_ids = [f["fact_id"] for f in facts if f["fact_id"].endswith("-dup")]
    assert dup_ids
    by_id = {f["fact_id"]: f for f in facts}
    for dup_id in dup_ids[:10]:
        original = by_id[dup_id.rsplit("-dup", 1)[0]]
        duplicate = by_id[dup_id]
        assert duplicate["payload_digest"] == original["payload_digest"]
        assert duplicate["event_time"] == original["event_time"]


def test_generator_no_network_dependency():
    """断网降级：生成器源码不依赖任何网络库（纯本地伪随机）。"""
    source = (PROJECT_ROOT / "src" / "ifh" / "seed" / "stress_gen.py").read_text(encoding="utf-8")
    for forbidden in ("import socket", "import requests", "urllib", "http.client", "httpx"):
        assert forbidden not in source, f"生成器不得依赖网络库：{forbidden}"


def test_write_and_load_roundtrip(tmp_path):
    """落盘与读回：jsonl 行数与内容一致（sort_keys 保证可复现）。"""
    facts, stats = generate_stress_facts(rows=200, seed=7)
    written = write_stress_files(facts, tmp_path, stats=stats)
    loaded = load_stress_facts(tmp_path / "stress_facts.jsonl")
    assert len(loaded) == len(facts)
    assert loaded[0]["fact_id"] == facts[0]["fact_id"]
    assert written.sha256_jsonl


# ---------------------------------------------------------------- 压测路径（缩减规模）


def test_stress_perf_small_scale_meets_thresholds(tmp_path):
    """缩减规模（2000 条）跑同一代码路径：p95 < 200 ms、重建一致、指标齐全。"""
    metrics = run_stress_perf(rows=2000, seed=42, queries=10, db_dir=tmp_path)
    assert metrics["p95_passed"] is True
    assert metrics["p95_ms"] < 200.0
    assert metrics["rebuild_consistent"] is True
    assert metrics["rows"] >= 2000
    assert metrics["merge_throughput_per_s"] > 0
    assert metrics["insert_peak_memory_mb"] > 0
    for key in ("p50_ms", "p95_ms", "p99_ms", "rebuild_s", "merge_s"):
        assert key in metrics


def test_stress_report_marks_non_accuracy(tmp_path):
    """报告注明压测集不参与精度判定（与金标准隔离）。"""
    metrics = run_stress_perf(rows=500, seed=42, queries=5, db_dir=tmp_path)
    out = write_stress_report(metrics, tmp_path / "stress-perf.md")
    text = out.read_text(encoding="utf-8")
    assert "不参与精度判定" in text
    assert "tests/gold" in text
    assert "p95" in text and "重建" in text


def test_run_stress_perf_script_cli():
    """一条命令复现：脚本退出码 0 且报告落 reports/ 固定路径。"""
    result = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "run_stress_perf.py"),
         "--rows", "2000", "--queries", "10"],
        capture_output=True, text=True, cwd=str(PROJECT_ROOT), encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert REPORT_PATH.is_file()
    text = REPORT_PATH.read_text(encoding="utf-8")
    assert "不参与精度判定" in text