"""任务 57：导入断点续跑与幂等重入测试。

断言组对齐 task.json id 57 的 steps：中途失败后续跑总数正确、重复执行同一片
不增加事实数；另加进度落 settings 可见、分片基线、无进度重入幂等去重。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from ifh.seed.importer import TicketImporter
from ifh.storage.store import EvidenceStore

AT = "2027-01-03T09:00:00+08:00"


@pytest.fixture()
def store(tmp_path: Path) -> EvidenceStore:
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


def _ticket_rows(count: int) -> list:
    rows = []
    for i in range(count):
        rows.append({
            "工单号": f"TK-EXAMPLE-{i + 1:04d}",
            "接口编码": f"IFACE-{i % 6 + 1:02d}",
            "错误码": "ORA-12154",
            "错误描述": f"接口 {i % 6 + 1} 连接超时样例（第 {i + 1} 条）",
            "处理人": f"E{2000 + i}",
            "完成时间": f"2026-{1 + (i % 6):02d}-{1 + (i % 28):02d}T10:00:00+08:00",
            "出处": f"TK-EXAMPLE-{i + 1:04d}",
        })
    return rows


def _write_csv(path: Path, rows: list) -> Path:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()), lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)
    return path


# ---------------------------------------------------------------- 分片基线


def test_sharded_import_baseline(store, tmp_path):
    """分片导入基线：100 行 / 片大小 20 → 5 片全导，进度落 settings。"""
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(100))
    rep = TicketImporter(store, batch_date="2026-12-01").import_sharded(path, shard_size=20)

    assert rep.total_rows == 100
    assert rep.imported == 100
    assert rep.shard_size == 20
    assert rep.completed_shards == 5
    assert rep.remaining_shards == 0
    assert store.fact_count() == 100
    # 进度可见
    progress = json.loads(store.get_setting("import_progress::tickets"))
    assert progress["completed_shards"] == 5
    assert progress["total_shards"] == 5


# ---------------------------------------------------------------- 断点续跑


def test_resume_after_mid_failure_correct_total(store, tmp_path, monkeypatch):
    """中途失败后续跑总数正确：第 3 片提交失败 → 续跑补齐，总 100 条不重不漏。"""
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(100))

    # 让第 3 次 insert_facts_bulk 抛错（模拟第 3 片提交时中断）
    original = store.insert_facts_bulk
    call_count = {"n": 0}

    def flaky(facts):
        call_count["n"] += 1
        if call_count["n"] == 3:
            raise RuntimeError("模拟中断：第 3 片提交失败")
        return original(facts)

    monkeypatch.setattr(store, "insert_facts_bulk", flaky)

    importer = TicketImporter(store, batch_date="2026-12-01")
    with pytest.raises(RuntimeError):
        importer.import_sharded(path, shard_size=20)

    # 中断时：前 2 片已提交（40 条），进度停在 2
    assert store.fact_count() == 40
    progress = json.loads(store.get_setting("import_progress::tickets"))
    assert progress["completed_shards"] == 2

    # 续跑：新导入器重载进度（已完成 2 片）+ 已有键 → 跳过前 2 片，补 3–5 片
    importer2 = TicketImporter(store, batch_date="2026-12-01")
    rep2 = importer2.import_sharded(path, shard_size=20)
    assert rep2.resumed_from_shard == 2
    assert rep2.imported == 60
    assert rep2.completed_shards == 5
    assert rep2.remaining_shards == 0
    # 总数正确：40 + 60 = 100，不重不漏
    assert store.fact_count() == 100


def test_reentry_same_shard_no_increase(store, tmp_path):
    """重复执行同一片不增加事实数：进度完整时重跑全跳过，事实数不变。"""
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(100))
    TicketImporter(store, batch_date="2026-12-01").import_sharded(path, shard_size=20)
    assert store.fact_count() == 100

    # 重跑（进度完整）：所有片已完成 → 全跳过 → 0 新增
    rep = TicketImporter(store, batch_date="2026-12-01").import_sharded(path, shard_size=20)
    assert rep.imported == 0
    assert rep.resumed_from_shard == 5
    assert store.fact_count() == 100, "重复执行同一片不增加事实数"


def test_reentry_without_progress_dedupes(store, tmp_path):
    """无进度重入幂等去重：清掉进度后重导同文件，按 digest+source_ref 去重不重复落。"""
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(100))
    TicketImporter(store, batch_date="2026-12-01").import_sharded(path, shard_size=20)
    assert store.fact_count() == 100

    # 清掉进度（模拟进度丢失但事实已入库）→ 重导：每片都重处理，但去重拦住全部
    store.set_setting("import_progress::tickets", "", note="清除进度模拟重入")
    rep = TicketImporter(store, batch_date="2026-12-01").import_sharded(path, shard_size=20)
    assert rep.imported == 0, "去重应拦住全部已入库事实"
    assert rep.duplicates == 100
    assert store.fact_count() == 100, "重入不增加事实数"


# ---------------------------------------------------------------- 进度可见与报告


def test_progress_remaining_shards_visible(store, tmp_path, monkeypatch):
    """界面显示导入进度与剩余片数：部分导入后报告含剩余片数，settings 有游标。"""
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(100))
    original = store.insert_facts_bulk
    call_count = {"n": 0}

    def fail_at_3(facts):
        call_count["n"] += 1
        if call_count["n"] == 3:
            raise RuntimeError("中断")
        return original(facts)

    monkeypatch.setattr(store, "insert_facts_bulk", fail_at_3)
    importer = TicketImporter(store, batch_date="2026-12-01")
    with pytest.raises(RuntimeError):
        importer.import_sharded(path, shard_size=20)

    # 进度落 settings：已完成 2 片 / 共 5 片 → 剩余 3 片
    progress = json.loads(store.get_setting("import_progress::tickets"))
    assert progress["completed_shards"] == 2
    assert progress["total_shards"] == 5
    assert progress["cursor"] == 40  # 游标 = 已导条数

    # 续跑报告渲染含「分片续跑 … 剩余 … 片」
    rep = TicketImporter(store, batch_date="2026-12-01").import_sharded(path, shard_size=20)
    text = rep.render()
    assert "分片续跑" in text
    assert "剩余" in text and "0 片" in text
    assert rep.remaining_shards == 0


def test_shard_size_one_edge(store, tmp_path):
    """片大小 1 的边界：100 行 → 100 片，逐片提交续跑正确。"""
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(100))
    rep = TicketImporter(store, batch_date="2026-12-01").import_sharded(path, shard_size=1)
    assert rep.completed_shards == 100
    assert rep.imported == 100
    assert store.fact_count() == 100
    # 重跑全跳过
    rep2 = TicketImporter(store, batch_date="2026-12-01").import_sharded(path, shard_size=1)
    assert rep2.imported == 0
    assert store.fact_count() == 100