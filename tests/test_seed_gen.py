"""任务 56：压力集与冷启动数据可重复生成测试。

断言组对齐 task.json id 56 的 steps：同一 seed 重跑得到逐字节相同的输出、
生成过程不发起网络请求；另加已落盘产物可被读回/导入（与任务 55 导入器集成）。
"""

from __future__ import annotations

import hashlib
import json
import socket
import importlib.util
from pathlib import Path

import pytest

from ifh.seed.importer import TicketImporter
from ifh.seed.stress_gen import (
    generate_stress_facts,
    load_stress_facts,
    write_stress_files,
)
from ifh.storage.store import EvidenceStore

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STRESS_DIR = PROJECT_ROOT / "tests" / "stress"
SEED_SAMPLES_DIR = PROJECT_ROOT / "tests" / "seed_samples"


def _load_gen_module():
    """scripts/ 不是包，用文件路径装载生成脚本（与压测/骨架测试同法）。"""
    path = PROJECT_ROOT / "scripts" / "gen_stress_set.py"
    spec = importlib.util.spec_from_file_location("gen_stress_set", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- 逐字节可重跑


def test_same_seed_byte_identical_stress(tmp_path):
    """同一 seed 重跑压力集得到逐字节相同的输出（sha256 核对）。"""
    facts_a, stats_a = generate_stress_facts(rows=500, seed=42, interface_base=6)
    facts_b, stats_b = generate_stress_facts(rows=500, seed=42, interface_base=6)
    assert facts_a == facts_b

    written_a = write_stress_files(facts_a, tmp_path / "a", stats=stats_a)
    written_b = write_stress_files(facts_b, tmp_path / "b", stats=stats_b)
    assert written_a.sha256_jsonl == written_b.sha256_jsonl
    assert written_a.sha256_csv == written_b.sha256_csv
    # 文件内容逐字节相同
    assert (tmp_path / "a" / "stress_facts.jsonl").read_bytes() == \
           (tmp_path / "b" / "stress_facts.jsonl").read_bytes()


def test_same_seed_byte_identical_cold_start(tmp_path, monkeypatch):
    """同一 seed 重跑冷启动样例逐字节相同。"""
    gen = _load_gen_module()
    monkeypatch.setattr(gen, "PROJECT_ROOT", tmp_path)
    stats_a = gen.generate_cold_start_samples(50, seed=7, out_dir=tmp_path / "a")
    stats_b = gen.generate_cold_start_samples(50, seed=7, out_dir=tmp_path / "b")
    csv_a = (tmp_path / "a" / "cold_start_tickets.csv").read_bytes()
    csv_b = (tmp_path / "b" / "cold_start_tickets.csv").read_bytes()
    assert csv_a == csv_b
    assert stats_a["rows"] == stats_b["rows"] == 50
    assert stats_a["missing_source_rows"] == stats_b["missing_source_rows"]


def test_different_seeds_differ(tmp_path):
    """不同 seed 输出不同（伪随机分布真的在变）。"""
    facts_a, _ = generate_stress_facts(rows=200, seed=1)
    facts_b, _ = generate_stress_facts(rows=200, seed=2)
    assert facts_a != facts_b


# ---------------------------------------------------------------- 断网降级


def test_generation_makes_no_network_calls(tmp_path, monkeypatch):
    """生成过程不发起任何网络请求（socket 被拦截即报错）。"""
    def _blocked(*args, **kwargs):
        raise AssertionError("生成过程不得发起网络请求")

    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)

    # 压力集生成 + 落盘（纯本地伪随机）
    facts, stats = generate_stress_facts(rows=300, seed=42, garbage_rate=0.01,
                                         duplicate_rate=0.02)
    write_stress_files(facts, tmp_path / "stress", stats=stats)
    assert stats.rows == 300

    # 冷启动样例生成（csv + xlsx，纯本地）
    gen = _load_gen_module()
    monkeypatch.setattr(gen, "PROJECT_ROOT", tmp_path)
    cold_stats = gen.generate_cold_start_samples(30, seed=7, out_dir=tmp_path / "cold")
    assert cold_stats["rows"] == 30


def test_stress_gen_source_has_no_network_imports():
    """生成器源码禁含网络库（断网降级的静态保证）。"""
    source = (PROJECT_ROOT / "src" / "ifh" / "seed" / "stress_gen.py").read_text(encoding="utf-8")
    for forbidden in ("import socket", "import requests", "import urllib",
                      "import httpx", "http.client"):
        assert forbidden not in source, f"生成器不得依赖网络库：{forbidden}"


# ---------------------------------------------------------------- 已落盘产物可用


def test_stress_artifacts_on_disk_loadable():
    """tests/stress/ 压力集产物可被读回（首行字段齐备）。"""
    jsonl = STRESS_DIR / "stress_facts.jsonl"
    if not jsonl.exists():
        pytest.skip("压力集尚未生成（跑 scripts/gen_stress_set.py）")
    facts = load_stress_facts(jsonl)
    assert len(facts) >= 100_000, "压力集应为 10^5 量级"
    first = facts[0]
    for key in ("fact_id", "interface_code", "normalized_error_code", "error_text",
                "payload_digest", "batch_date", "source_ref", "source_line"):
        assert key in first, f"压力集事实缺字段 {key}"


def test_cold_start_samples_importable(tmp_path):
    """tests/seed_samples/ 冷启动样例可被任务 55 导入器导入（集成校验）。"""
    csv_path = SEED_SAMPLES_DIR / "cold_start_tickets.csv"
    if not csv_path.exists():
        pytest.skip("冷启动样例尚未生成（跑 scripts/gen_stress_set.py --cold-start）")

    store = EvidenceStore(tmp_path / "ev.db")
    store.migrate()
    try:
        report = TicketImporter(store, batch_date="2026-12-01").import_file(csv_path)
        # 200 条样例、5% 缺出处 → 导入约 190 条、跳过约 10 条
        assert report.total_rows == 200
        assert report.imported > 0
        assert report.skipped_no_source > 0, "冷启动样例应含缺出处行（导入器跳过并计数）"
        assert store.fact_count() == report.imported
        # 导入报告可渲染
        assert "冷启动导入报告" in report.render()
    finally:
        store.close()
