"""任务 4：文件投递 adapter 测试（统一契约 + CSV/xlsx + 脏数据不丢弃）。

断言组对齐 task.json id 4 的 steps：正常 8 行、缺列报错、多表头、
合并单元格、GB18030 生僻字、乱码行、重复行；另加半截文件与契约校验。
"""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import pytest

from ifh.adapters.base import (
    AdapterError,
    FAULT_EVENT_FIELDS,
    REQUIRED_EVENT_FIELDS,
    SourceAdapter,
    validate_event,
)
from ifh.adapters.file_drop import (
    FileDropAdapter,
    read_drop_dir,
    read_drop_file,
)
from ifh.models import ParseStatus

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES = PROJECT_ROOT / "tests" / "samples"


def _write_csv(path: Path, rows: list[list[str]], *, encoding: str = "utf-8",
               crlf: bool = True, bom: bool = True) -> None:
    """写 CSV 样例；BOM 只加在文件头（真实导出如此），逐行编码一致。"""
    newline = "\r\n" if crlf else "\n"
    buf = io.BytesIO()
    for i, row in enumerate(rows):
        line = ",".join(row) + newline
        enc = encoding
        if bom and i == 0:
            enc = "utf-8-sig"
        buf.write(line.encode(enc))
    path.write_bytes(buf.getvalue())


NORMAL_8_ROWS = [
    ["日志时间", "接口编码", "调用方系统", "错误码", "错误描述", "请求报文", "批次号"],
    ["2026-12-01T08:00:01+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-12154",
     "调用订单提交接口时数据库连接超时", '{"order_type":"OUTPATIENT"}', "ESB-20261201"],
    ["2026-12-01T08:05:12+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-12154",
     "订单提交接口数据库连接超时，等待 30 秒后仍未获得连接", '{"order_type":"INPATIENT"}', "ESB-20261201"],
    ["2026-12-01T09:10:03+08:00", "LIS-REPORT-QUERY", "LIS", "",
     "检验报告回传缺少必填字段 reportType，无法写入索引", '{"report_type":"LAB"}', "ESB-20261201"],
    ["2026-12-01T10:00:44+08:00", "EMR-DOC-SUBMIT", "电子病历", "HTTP_502",
     "Bad Gateway: upstream returned an invalid response", '{"doc_id":"D-1"}', "ESB-20261201"],
    ["2026-12-01T11:20:18+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-01017",
     "用户名/口令无效，请核对只读服务账号口令轮换记录", '{"order_type":"OUTPATIENT"}', "ESB-20261201"],
    ["2026-12-01T13:40:55+08:00", "RIS-IMAGE-UPLOAD", "影像", "SocketTimeoutException",
     "影像上传连接池耗尽，获取连接等待超时", '{"study_id":"S-9"}', "ESB-20261201"],
    ["2026-12-01T15:02:31+08:00", "LIS-REPORT-QUERY", "LIS", "ORA-00020",
     "最大连接数已达到，请释放会话后重试", '{"report_type":"RADILOGY"}', "ESB-20261201"],
    ["2026-12-01T16:33:09+08:00", "EMR-DOC-SUBMIT", "电子病历", "",
     "病历提交接口锁等待超时，事务回滚", '{"doc_id":"D-2"}', "ESB-20261201"],
]


def test_field_spec_aligns_with_spec(tmp_path):
    """契约：字段规范与 spec.md §2.1 逐字段对齐，必填清单正确。"""
    names = [f[0] for f in FAULT_EVENT_FIELDS]
    assert names == [
        "event_time", "ingest_time", "interface_code", "caller_system",
        "raw_error_code", "normalized_error_code", "error_text",
        "payload_digest", "payload_shape", "source_ref", "source_line",
    ]
    assert REQUIRED_EVENT_FIELDS == (
        "event_time", "ingest_time", "interface_code", "error_text",
        "payload_digest", "source_ref", "source_line",
    )
    # 必填字段缺失要显式报错（不静默补默认值）
    from dataclasses import replace

    from ifh.models import FaultEvent

    broken = replace(
        FaultEvent(
            event_time="2026-12-01T08:00:00+08:00", ingest_time="2026-12-01T08:00:00+08:00",
            interface_code="X", caller_system="", raw_error_code="", normalized_error_code="",
            error_text="t", payload_digest="d", payload_shape="", source_ref="s", source_line=1,
        ),
        interface_code="",
    )
    with pytest.raises(AdapterError) as exc_info:
        validate_event(broken)
    assert exc_info.value.error_code == "EVENT_FIELD_MISSING"


def test_valid_eight_rows_all_collected(tmp_path):
    """正常 8 行：产出 8 条 FaultEvent，出处行号可回指。"""
    src = SAMPLES / "drop_normal_8rows.csv"
    result = read_drop_file(src)
    assert len(result.events) == 8, f"应采集 8 条，实际 {len(result.events)}"
    assert result.failure_count == 0
    assert result.duplicate_rows == 0
    for event in result.events:
        validate_event(event)  # 必填字段齐备
        assert event.source_ref == "drop_normal_8rows.csv"
        assert event.source_line >= 2  # 表头占第 1 行
        assert event.parse_status == ParseStatus.OK.value
        assert event.payload_digest  # 摘要必填（缺报文时走退化口径）
    # 行号与源文件物理行对应：第 2 行是第一条数据
    lines = src.read_text(encoding="utf-8-sig").splitlines()
    assert "ORA-12154" in lines[result.events[0].source_line - 1]
    # 缺错误码的行由文案派生标准化码
    derived = [e for e in result.events if e.raw_error_code == ""]
    assert derived and all(e.normalized_error_code for e in derived)


def test_missing_column_raises_hard_error(tmp_path):
    """缺列：表头缺必填列直接报错，不静默补默认值。"""
    bad = tmp_path / "bad_header.csv"
    rows = [r[:] for r in NORMAL_8_ROWS]
    rows[0] = ["日志时间", "接口编码", "错误码", "错误描述"]  # 缺请求报文列没关系，缺接口编码才是硬伤
    rows[0][1] = "不认识的列名"
    _write_csv(bad, rows)
    with pytest.raises(AdapterError) as exc_info:
        read_drop_file(bad)
    assert exc_info.value.error_code == "COLUMN_MISSING"
    assert "接口编码" in exc_info.value.message or "interface_code" in exc_info.value.message


def test_repeated_header_rows_skipped_not_dropped_as_dirty(tmp_path):
    """多表头：数据区重复出现的表头行跳过并计数，不当脏行报废。"""
    src = tmp_path / "multi_header.csv"
    rows = [r[:] for r in NORMAL_8_ROWS]
    rows.insert(4, NORMAL_8_ROWS[0])  # 中间插一行重复表头
    _write_csv(src, rows)
    result = read_drop_file(src)
    assert len(result.events) == 8
    assert result.skipped_rows == 1
    assert result.failure_count == 0


def test_xlsx_merged_cells_expanded(tmp_path):
    """合并单元格：取消合并并填充，必填列不出现空洞。"""
    import openpyxl

    src = tmp_path / "merged.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    header = ["日志时间", "接口编码", "错误码", "错误描述", "请求报文"]
    sheet.append(header)
    # 两行共用一个合并的「接口编码」格（现场分组导出常见）
    sheet.append(["2026-12-02T08:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154",
                  "连接超时", '{"a":1}'])
    sheet.append(["2026-12-02T08:01:00+08:00", None, "ORA-12154",
                  "连接超时复发", '{"a":2}'])
    sheet.merge_cells("B2:B3")
    workbook.save(src)

    result = read_drop_file(src)
    assert len(result.events) == 2, "合并单元格不应把第二行判成缺列"
    assert result.events[1].interface_code == "HIS-ORDER-SUBMIT"
    assert result.failure_count == 0


def test_xlsx_truncated_file_reports_explicitly(tmp_path):
    """半截文件：xlsx 打不开时报 FILE_TRUNCATED，不静默。"""
    src = tmp_path / "truncated.xlsx"
    src.write_bytes(b"PK\x03\x04garbage-not-a-real-zip")
    with pytest.raises(AdapterError) as exc_info:
        read_drop_file(src)
    assert exc_info.value.error_code == "FILE_TRUNCATED"


def test_gb18030_rare_chars_decodable(tmp_path):
    """GB18030 生僻字：UTF-8 失败按 GB18030 兜底，生僻字不丢。"""
    src = tmp_path / "gb18030.csv"
    header = NORMAL_8_ROWS[0]
    rare_row = ["2026-12-03T09:00:00+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-12154",
                "接口呇犇𠮷报错：连接被重置，𠮷字生僻码也要能入库", '{"x":1}', "ESB-20261203"]
    buf = io.BytesIO()
    buf.write((",".join(header) + "\r\n").encode("utf-8-sig"))
    buf.write((",".join(rare_row) + "\r\n").encode("gb18030"))
    src.write_bytes(buf.getvalue())

    result = read_drop_file(src)
    assert len(result.events) == 1
    assert "𠮷" in result.events[0].error_text
    assert "犇" in result.events[0].error_text


def test_undecodable_row_marked_not_dropped(tmp_path):
    """乱码行：标「不可解析」并计入失败计数，其它行照常入库。"""
    src = tmp_path / "mixed_bad.csv"
    rows = [r[:] for r in NORMAL_8_ROWS]
    # 第 5 行（索引 4）写成无法解码的字节
    buf = io.BytesIO()
    for i, row in enumerate(rows):
        line = ",".join(row) + "\r\n"
        if i == 4:
            buf.write(b"\x80\x81\x82\xff\xfe corrupted bytes\r\n")
        else:
            buf.write(line.encode("utf-8-sig" if i == 0 else "utf-8"))
    src.write_bytes(buf.getvalue())

    result = read_drop_file(src)
    assert result.failure_count == 1
    failure = result.failures[0]
    assert failure.error_code == "ROW_UNDECODABLE"
    assert failure.parse_status == ParseStatus.UNPARSEABLE.value
    assert len(result.events) == 7  # 8 行数据坏 1 行，其余 7 行不受影响


def test_duplicate_rows_deduped_by_digest(tmp_path):
    """重复行：同报文同刻重复投递去重；同报文不同时刻属复发，各留一条。"""
    src = tmp_path / "dup.csv"
    rows = [r[:] for r in NORMAL_8_ROWS]
    dup_same_time = rows[1][:]
    dup_new_time = rows[1][:]
    dup_new_time[0] = "2026-12-01T20:00:00+08:00"  # 同报文、不同时刻 = 复发
    rows.append(dup_same_time)
    rows.append(dup_new_time)
    _write_csv(src, rows)

    result = read_drop_file(src)
    assert result.duplicate_rows == 1, "同报文同刻重复只算 1 条重复"
    assert len(result.events) == 9  # 8 + 复发 1 条
    # 样例里第 2 行与第 6 行本来就用同一份请求报文（不同错误码），
    # 加上补进来的「不同时刻复发」行，同摘要共 3 条、时刻互不相同——
    # 这正是「同一报文的复发各留一条」的口径（任务 1 取舍 1）。
    digests = [e.payload_digest for e in result.events]
    target = result.events[0].payload_digest
    assert digests.count(target) == 3
    times = sorted(e.event_time for e in result.events if e.payload_digest == target)
    assert len(set(times)) == 3, "同摘要的三条事实时刻必须互不相同（否则复发检测失效）"


def test_adapter_contract_collect_returns_events(tmp_path):
    """统一契约：SourceAdapter.collect() → List[FaultEvent]。"""
    src = SAMPLES / "drop_normal_8rows.csv"
    adapter = FileDropAdapter(src)
    assert isinstance(adapter, SourceAdapter)
    events = adapter.collect()
    assert len(events) == 8
    assert all(hasattr(e, "source_line") for e in events)
    detail = adapter.collect_detail()
    assert detail.summary()["collected"] == 8
    assert detail.summary()["failures"] == 0


def test_read_drop_dir_isolated_per_file(tmp_path):
    """投递目录：坏文件不拖垮好文件，文件级失败进各自 failures。"""
    drop = tmp_path / "drop"
    drop.mkdir()
    (drop / "good.csv").write_bytes((SAMPLES / "drop_normal_8rows.csv").read_bytes())
    (drop / "truncated.xlsx").write_bytes(b"PK\x03\x04half")
    (drop / "ignore.txt.bak").write_text("not a drop file", encoding="utf-8")

    results = read_drop_dir(drop)
    by_name = {r.source_ref: r for r in results}
    assert len(by_name["good.csv"].events) == 8
    assert by_name["truncated.xlsx"].failures[0].error_code == "FILE_TRUNCATED"
    assert "ignore.txt.bak" not in by_name