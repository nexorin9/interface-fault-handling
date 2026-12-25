"""任务 55：历史工单冷启动导入器测试。

断言组对齐 task.json id 55 的 steps：100 条样例导入生成 100 条事实、重复导入
数量不变、缺出处行被跳过并计数；另加列名变体容忍、字段映射、导入报告、xlsx。
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from ifh.seed.importer import (
    COLUMN_ALIASES,
    ImportReport,
    TicketImporter,
    read_tickets,
)
from ifh.storage.store import EvidenceStore

AT = "2027-01-02T09:00:00+08:00"


@pytest.fixture()
def store(tmp_path: Path) -> EvidenceStore:
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


def _ticket_rows(count: int, *, missing_source_at: set = frozenset()) -> list:
    """count 条工单行；missing_source_at 中的行序号出处留空（应被跳过）。"""
    rows = []
    for i in range(count):
        rows.append({
            "工单号": f"TK-EXAMPLE-{i + 1:04d}",
            "接口编码": f"IFACE-{i % 6 + 1:02d}",
            "错误码": "ORA-12154" if i % 3 == 0 else "HTTP_502",
            "错误描述": f"接口 {i % 6 + 1} 报错样例：连接超时或网关无响应（第 {i + 1} 条）",
            "处理人": f"E{2000 + i}",
            "完成时间": f"2026-{1 + (i % 6):02d}-{1 + (i % 28):02d}T10:00:00+08:00",
            "出处": "" if i in missing_source_at else f"TK-EXAMPLE-{i + 1:04d}",
        })
    return rows


def _write_csv(path: Path, rows: list, header: list | None = None) -> Path:
    header = header or list(rows[0].keys())
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=header, lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)
    return path


# ---------------------------------------------------------------- 基本导入


def test_import_100_tickets_creates_100_facts(store, tmp_path):
    """100 条样例导入生成 100 条事实（出处齐备）。"""
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(100))
    importer = TicketImporter(store, batch_date="2026-12-01")
    report = importer.import_file(path)

    assert report.total_rows == 100
    assert report.imported == 100
    assert report.skipped_no_source == 0
    assert report.duplicates == 0
    assert report.errors == 0
    assert store.fact_count() == 100
    # 事实是 manual 来源、采集态、立即可检索
    facts = store.fetch_facts(source_kind="manual")
    assert len(facts) == 100
    assert all(f.state == "采集" for f in facts)
    assert all(f.card_eligible for f in facts)


def test_missing_source_rows_skipped_and_counted(store, tmp_path):
    """出处列缺失的行不导入并计入跳过数（R1：无出处不进事实层）。"""
    missing = {3, 17, 42, 99}  # 4 行缺出处
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(100, missing_source_at=missing))
    importer = TicketImporter(store, batch_date="2026-12-01")
    report = importer.import_file(path)

    assert report.total_rows == 100
    assert report.skipped_no_source == 4
    assert report.imported == 96
    assert store.fact_count() == 96
    # 报告可渲染（含跳过数）
    text = report.render()
    assert "跳过" in text and "4" in text


def test_reimport_is_idempotent(store, tmp_path):
    """重复导入不重复落（payload_digest + source_ref 幂等去重）。"""
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(100))
    importer = TicketImporter(store, batch_date="2026-12-01")
    first = importer.import_file(path)
    assert first.imported == 100
    assert store.fact_count() == 100

    # 同文件重导：新导入器实例（重新加载已有键）→ 全部计重复，事实数不变
    importer2 = TicketImporter(store, batch_date="2026-12-01")
    second = importer2.import_file(path)
    assert second.imported == 0
    assert second.duplicates == 100
    assert store.fact_count() == 100, "重复导入不增加事实数"


def test_partial_reimport_only_adds_new(store, tmp_path):
    """部分新增：第二批新工单只导入增量，已有的去重。"""
    path1 = _write_csv(tmp_path / "batch1.csv", _ticket_rows(50))
    TicketImporter(store, batch_date="2026-12-01").import_file(path1)
    assert store.fact_count() == 50

    # 第二批：前 50 条同出处（重复）+ 50 条新出处
    rows = _ticket_rows(50) + _ticket_rows(50, missing_source_at=set())
    for i, row in enumerate(rows[50:]):
        row["工单号"] = f"TK-EXAMPLE-{i + 51:04d}"
        row["出处"] = f"TK-EXAMPLE-{i + 51:04d}"
    path2 = _write_csv(tmp_path / "batch2.csv", rows)
    report = TicketImporter(store, batch_date="2026-12-01").import_file(path2)

    assert report.duplicates == 50
    assert report.imported == 50
    assert store.fact_count() == 100


# ---------------------------------------------------------------- 列名变体与映射


def test_column_name_variants_tolerated(store, tmp_path):
    """容忍列名变体：三家导出工具写法 + 中英混写都映射到规范键。"""
    canonical_order = ["ticket_no", "interface_code", "error_code", "error_text",
                       "handled_by", "occurred_at", "source_ref"]
    canonical_keys = ["工单号", "接口编码", "错误码", "错误描述", "处理人", "完成时间", "出处"]
    variants = [
        ["工单号", "接口编码", "错误码", "错误描述", "处理人", "完成时间", "出处"],
        ["ticket_no", "interface_code", "error_code", "error_msg", "handled_by", "done_at", "source"],
        ["工单编号", "接口", "返回码", "异常信息", "处理人工号", "处理时间", "出处编号"],
    ]
    rows = _ticket_rows(10)
    for variant_index, header in enumerate(variants):
        db_path = tmp_path / f"ev-variant-{variant_index}.db"
        fresh = EvidenceStore(db_path)
        fresh.migrate()
        # 按变体表头写行（值取自规范键，顺序一致）
        path = tmp_path / f"tickets-variant-{variant_index}.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\r\n")
            writer.writerow(header)
            for row in rows:
                writer.writerow([row[key] for key in canonical_keys])

        records = read_tickets(path)
        assert len(records) == 10
        # 规范键齐全且非空（出处/工单号/接口码都映射到了）
        assert records[0]["ticket_no"]
        assert records[0]["interface_code"]
        assert records[0]["source_ref"]
        importer = TicketImporter(fresh, batch_date="2026-12-01")
        report = importer.import_file(path)
        assert report.imported == 10, f"表头 {header} 应映射成功"
        fresh.close()


def test_field_mapping_complete(store, tmp_path):
    """映射字段齐全：fault_kind / error_text / handled_by / occurred_at / source_ref。"""
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(5))
    importer = TicketImporter(store, batch_date="2026-12-01")
    importer.import_file(path)

    facts = store.fetch_facts(source_kind="manual")
    assert facts
    for fact in facts:
        assert fact.source_kind == "manual"
        assert fact.source_ref  # 出处
        assert fact.handled_by.startswith("E")  # 处理人工号
        assert fact.event_time  # occurred_at → event_time
        assert fact.error_text  # 错误描述（脱敏后）
        assert fact.fault_kind  # 故障类别（连接类/网关类等）
        assert fact.interface_code


def test_error_text_redacted_on_import(store, tmp_path):
    """导入即脱敏：工单错误描述里的手机号/姓名不落事实层。"""
    rows = _ticket_rows(3)
    rows[0]["错误描述"] = "联系 13812345678 患者张三 处理连接超时"
    path = _write_csv(tmp_path / "tickets.csv", rows)
    TicketImporter(store, batch_date="2026-12-01").import_file(path)

    facts = store.fetch_facts(source_kind="manual")
    texts = " ".join(f.error_text for f in facts)
    assert "13812345678" not in texts
    assert "张三" not in texts
    assert "[手机号已脱敏]" in texts or "[姓名已脱敏]" in texts


# ---------------------------------------------------------------- 导入报告与 xlsx


def test_import_report_by_interface_distribution(store, tmp_path):
    """导入报告含按接口码分布。"""
    path = _write_csv(tmp_path / "tickets.csv", _ticket_rows(60))
    report = TicketImporter(store, batch_date="2026-12-01").import_file(path)
    assert report.by_interface, "报告应有接口码分布"
    assert sum(report.by_interface.values()) == 60
    text = report.render()
    assert "按接口码分布" in text
    assert "IFACE-01" in text


def test_read_tickets_handles_bom_and_encoding(tmp_path):
    """csv 读取兜底：utf-8-sig BOM 与 gb18030 都能读。"""
    rows = _ticket_rows(3)
    # utf-8-sig（带 BOM）
    path_bom = tmp_path / "bom.csv"
    with path_bom.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()), lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)
    assert len(read_tickets(path_bom)) == 3

    # gb18030
    path_gb = tmp_path / "gb.csv"
    with path_gb.open("w", encoding="gb18030", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()), lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)
    assert len(read_tickets(path_gb)) == 3


def test_xlsx_import(store, tmp_path):
    """xlsx 工单导出也能导入（openpyxl 在则测，不在则跳过）。"""
    openpyxl = pytest.importorskip("openpyxl")
    rows = _ticket_rows(20)
    path = tmp_path / "tickets.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "历史工单"
    header = list(rows[0].keys())
    sheet.append(header)
    for row in rows:
        sheet.append([row[key] for key in header])
    workbook.save(path)

    records = read_tickets(path)
    assert len(records) == 20
    assert records[0]["source_ref"]

    report = TicketImporter(store, batch_date="2026-12-01").import_file(path)
    assert report.imported == 20
    assert store.fact_count() == 20


def test_column_aliases_cover_all_canonical_keys():
    """列名变体表覆盖全部规范键（每键至少一种写法）。"""
    for key in COLUMN_ALIASES:
        assert COLUMN_ALIASES[key], f"{key} 应有至少一种表头写法"
    # 规范键集合稳定
    assert set(COLUMN_ALIASES) == {
        "ticket_no", "interface_code", "error_code", "error_text",
        "handled_by", "occurred_at", "source_ref",
    }