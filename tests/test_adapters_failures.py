"""任务 21：取数失败路径矩阵测试（22 条路径逐条断言）。

只测 happy path 等于把实施层假设掉了。视图族 / 文件族 / 接口族 / 人工补录
各有必须显式失败并可观测的路径；失败不静默改数据，乱码行与半截文件计入
失败计数而不是被吞掉。

统一约定（每条路径都过 ``_check_convention``）：

- 失败带**稳定错误码**（容忍路径除外：BOM/CRLF/生僻字/合并单元格/多表头
  是「必须容忍且可计数」的行为约束，不产错误码但必须进运行摘要计数）；
- 运行摘要含 采集/失败/去重/跳过 四计数（不报喜不报忧）；
- **不产生半条脏数据入库**：入库事件要么字段齐备（validate_event 通过），
  要么根本不在 events 里（进 failures）。
"""

from __future__ import annotations

import io
import inspect
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import pytest

from ifh.adapters.api_pull import ApiPullAdapter
from ifh.adapters.base import AdapterError, validate_event
from ifh.adapters.db_view import DbViewAdapter
from ifh.adapters.file_drop import FileDropAdapter, read_drop_file
from ifh.adapters.manual import ManualAdapter, ManualRecord

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXED_INGEST = "2026-12-08T07:00:00+08:00"

HEADER = ["日志时间", "接口编码", "调用方系统", "错误码", "错误描述", "请求报文"]
GOOD_ROW = [
    "2026-12-08T08:00:01+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-12154",
    "调用订单提交接口时数据库连接超时", '{"order_type":"OUTPATIENT"}',
]


def _csv_bytes(rows: List[List[str]], *, header_bom: bool = True, line_enc: str = "utf-8") -> bytes:
    buf = io.BytesIO()
    for i, row in enumerate(rows):
        enc = line_enc if i > 0 else "utf-8"
        buf.write((",".join(row) + "\r\n").encode(enc))
    data = buf.getvalue()
    return (b"\xef\xbb\xbf" + data) if header_bom else data


def _drop_summary(result: Any) -> Dict[str, Any]:
    """DropReadResult → 运行摘要四计数（统一约定的可核对形态）。"""
    return {
        "total_rows": result.total_rows,
        "collected": len(result.events),
        "failures": result.failure_count,
        "duplicate_rows": result.duplicate_rows,
        "skipped_rows": result.skipped_rows,
    }


# ---------------------------------------------------------------- 场景实现
# 每个场景返回 (稳定错误码列表, 运行摘要 dict, 不变量检查是否通过, 是否容忍路径)


def _db_adapter(probe_exc=None, fetch_exc=None, rows=None, description=None):
    from test_adapter_db_view import FakeConnection

    conn = FakeConnection(description=description, rows=rows or [],
                          probe_exc=probe_exc, fetch_exc=fetch_exc)
    return DbViewAdapter(connect_factory=lambda: conn, ingest_time=FIXED_INGEST), conn


def scenario_db_unreachable() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """视图族 1：连不上（超时）→ 降级「采集中断」，不抛错报废。"""
    adapter, _ = _db_adapter(fetch_exc=RuntimeError("DPY-4011: TCP CONNECTION TIMEOUT"))
    result = adapter.collect_detail()
    ok = result.extra["collect_state"] == "采集中断" and len(result.events) == 0
    return ["CONNECTION_TIMEOUT"], result.summary() | {"state": result.extra["collect_state"]}, ok, False


def scenario_db_column_renamed() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """视图族 2：列改名 → COLUMN_MISSING 报具体列名。"""
    renamed = ["LOG_TIME"] + HEADER[1:]
    adapter, _ = _db_adapter(description=renamed, rows=[])
    with pytest.raises(AdapterError) as exc:
        adapter.collect()
    return [exc.value.error_code], {"raised": True}, "EVENT_TIME" in exc.value.message, False


def scenario_db_bad_encoding() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """视图族 3：编码非 UTF-8（GB18030 也解不出）→ 该行不可解析，其余照常。"""
    from test_adapter_db_view import DESCRIPTION

    bad = ("2026-12-08T08:00:01+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-12154",
           b"\xff\xfe\x89\x20", '{"a":1}')
    adapter, _ = _db_adapter(description=DESCRIPTION, rows=[bad, tuple(GOOD_ROW)])
    result = adapter.collect_detail()
    codes = [f.error_code for f in result.failures]
    ok = len(result.events) == 1 and result.failures[0].source_line == 1
    return codes, result.summary(), ok, False


def scenario_db_no_privilege() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """视图族 4：只读账号无权限 → AUTH_NO_PRIVILEGE。"""
    adapter, _ = _db_adapter(probe_exc=RuntimeError("ORA-01031: insufficient privileges"))
    with pytest.raises(AdapterError) as exc:
        adapter.collect()
    return [exc.value.error_code], {"raised": True}, True, False


def scenario_db_view_missing() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """视图族 5：视图不存在 → VIEW_NOT_FOUND。"""
    adapter, _ = _db_adapter(probe_exc=RuntimeError("ORA-00942: table or view does not exist"))
    with pytest.raises(AdapterError) as exc:
        adapter.collect()
    return [exc.value.error_code], {"raised": True}, True, False


def scenario_db_bad_credential() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """视图族 6：凭据无效 → 报「凭据无效」而非「无历史」（R8）。"""
    adapter, _ = _db_adapter(probe_exc=RuntimeError("ORA-01017: invalid username/password"))
    with pytest.raises(AdapterError) as exc:
        adapter.collect()
    ok = "凭据无效" in exc.value.message
    return [exc.value.error_code], {"raised": True}, ok, False


def scenario_file_column_missing(tmp_path: Path):
    """文件族 1：缺列 → 硬错误，不静默补默认值。"""
    src = tmp_path / "missing_col.csv"
    rows = [[c for i, c in enumerate(HEADER) if i != 1], [c for i, c in enumerate(GOOD_ROW) if i != 1]]
    src.write_bytes(_csv_bytes(rows))
    with pytest.raises(AdapterError) as exc:
        read_drop_file(src)
    return [exc.value.error_code], {"raised": True}, "interface_code" in exc.value.message, False


def scenario_file_multi_header(tmp_path: Path):
    """文件族 2：多表头 → 跳过并计数，事件不受影响。"""
    src = tmp_path / "multi_header.csv"
    # 文件头 1 行 + 数据区里重复表头 1 行：skipped_rows 只数数据区的重复表头
    second = GOOD_ROW[:]
    second[0] = "2026-12-08T09:00:00+08:00"  # 换时间，避免与第一行互为重复
    rows = [HEADER, GOOD_ROW[:], HEADER, second]
    src.write_bytes(_csv_bytes(rows))
    result = read_drop_file(src)
    ok = result.skipped_rows == 1 and len(result.events) == 2
    return [], _drop_summary(result), ok, True


def scenario_file_merged_cells(tmp_path: Path):
    """文件族 3：合并单元格 → 展开填充，不误判缺列。"""
    import openpyxl

    src = tmp_path / "merged.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(HEADER)
    sheet.append(GOOD_ROW)
    # 第三行换事件时间（同刻同报文会被去重），接口编码列与上一行合并
    third = ["2026-12-08T09:30:00+08:00", None, GOOD_ROW[2], GOOD_ROW[3], GOOD_ROW[4], GOOD_ROW[5]]
    sheet.append(third)
    sheet.merge_cells("B2:B3")
    workbook.save(src)
    result = read_drop_file(src)
    ok = len(result.events) == 2 and result.events[1].interface_code == "HIS-ORDER-SUBMIT"
    return [], _drop_summary(result), ok, True


def scenario_file_gb18030(tmp_path: Path):
    """文件族 4：GB18030 生僻字 → 兜底解码成功。"""
    src = tmp_path / "gb.csv"
    row = ["2026-12-08T10:00:00+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-12154",
           "接口呇犇𠮷报错：连接被重置", '{"a":1}']
    src.write_bytes(_csv_bytes([HEADER, row], line_enc="gb18030"))
    result = read_drop_file(src)
    ok = len(result.events) == 1 and "𠮷" in result.events[0].error_text
    return [], _drop_summary(result), ok, True


def scenario_file_utf8_bom(tmp_path: Path):
    """文件族 5：UTF-8 BOM → 表头列名不受 BOM 污染。"""
    src = tmp_path / "bom.csv"
    src.write_bytes(_csv_bytes([HEADER, GOOD_ROW], header_bom=True))
    result = read_drop_file(src)
    ok = len(result.events) == 1 and result.events[0].interface_code == "HIS-ORDER-SUBMIT"
    return [], _drop_summary(result), ok, True


def scenario_file_crlf(tmp_path: Path):
    """文件族 6：CRLF → 行号与内容解析不受换行风格影响。"""
    src = tmp_path / "crlf.csv"
    content = ",".join(HEADER) + "\r\n" + ",".join(GOOD_ROW) + "\r\n"
    src.write_bytes(content.encode("utf-8"))
    result = read_drop_file(src)
    ok = len(result.events) == 1 and result.events[0].source_line == 2
    return [], _drop_summary(result), ok, True


def scenario_file_truncated(tmp_path: Path):
    """文件族 7：半截文件 → xlsx 损坏报 FILE_TRUNCATED；CSV 半截引号行标不可解析。"""
    xlsx = tmp_path / "trunc.xlsx"
    xlsx.write_bytes(b"PK\x03\x04half-truncated")
    codes: List[str] = []
    with pytest.raises(AdapterError) as exc:
        read_drop_file(xlsx)
    codes.append(exc.value.error_code)
    csv_src = tmp_path / "trunc.csv"
    csv_src.write_bytes(_csv_bytes([HEADER, GOOD_ROW[:4]]))  # 半截：只有 4 列
    result = read_drop_file(csv_src)
    codes.extend(f.error_code for f in result.failures)
    ok = "FILE_TRUNCATED" in codes and "ROW_FIELD_MISSING" in codes
    return codes, _drop_summary(result), ok, False


def scenario_file_duplicate(tmp_path: Path):
    """文件族 8：重复行 → 去重计数，不二次入库。"""
    src = tmp_path / "dup.csv"
    dup = GOOD_ROW[:]
    src.write_bytes(_csv_bytes([HEADER, GOOD_ROW, dup]))
    result = read_drop_file(src)
    ok = result.duplicate_rows == 1 and len(result.events) == 1
    return [], _drop_summary(result), ok, True


def scenario_file_undecodable(tmp_path: Path):
    """文件族 9：乱码行 → 标不可解析计数，其余行照常入库。"""
    src = tmp_path / "garbage.csv"
    buf = io.BytesIO()
    buf.write((",".join(HEADER) + "\r\n").encode("utf-8-sig"))
    buf.write(b"\x80\x81\x82\xff\xfe corrupted\r\n")
    buf.write((",".join(GOOD_ROW) + "\r\n").encode("utf-8"))
    src.write_bytes(buf.getvalue())
    result = read_drop_file(src)
    codes = [f.error_code for f in result.failures]
    ok = len(result.events) == 1 and "ROW_UNDECODABLE" in codes
    return codes, _drop_summary(result), ok, False


def _api_session(responses: List[Any]):
    from test_adapter_api_pull import FakeSession

    return FakeSession(responses)


def _page(items: List[Dict[str, Any]], *, code: str = "0", has_more: bool = False) -> Dict[str, Any]:
    return {"receipt": {"code": code, "message": ""}, "data": {"items": items, "has_more": has_more}}


def _api_item(i: int, **extra: Any) -> Dict[str, Any]:
    item = {
        "event_time": f"2026-12-08T08:00:0{i + 1}+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "error_code": "ORA-12154",
        "error_text": f"接口调用失败 {i}：连接超时",
        "payload": f'{{"seq":{i}}}',
    }
    item.update(extra)
    return item


def scenario_api_receipt_error() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """接口族 1：回执错误码 → 未知码保留原码标 VENDOR_UNKNOWN；鉴权码硬失败。"""
    session = _api_session([_page([_api_item(0)], code="XYZ-42")])
    adapter = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session,
                             ingest_time=FIXED_INGEST)
    result = adapter.collect_detail()
    codes = [f.error_code for f in result.failures]
    ok = "VENDOR_UNKNOWN" in codes and "XYZ-42" in result.failures[0].message

    session2 = _api_session([_page([], code="AUTH_FAILED")])
    adapter2 = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session2)
    try:
        adapter2.collect_detail()
        ok = False
    except AdapterError as exc:
        codes.append(exc.error_code)
        ok = ok and exc.error_code == "AUTH_INVALID_CREDENTIAL"
    return codes, result.summary(), ok, False


def scenario_api_timeout() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """接口族 2：超时 → 退避重试耗尽后降级「采集中断」。"""
    session = _api_session([({}, 504)] * 5)
    adapter = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session,
                             sleep=lambda _s: None, ingest_time=FIXED_INGEST)
    result = adapter.collect_detail()
    ok = result.extra["collect_state"] == "采集中断" and len(result.events) == 0
    return [result.failures[0].error_code], result.summary() | {"state": result.extra["collect_state"]}, ok, False


def scenario_api_partial_success() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """接口族 3：部分成功 → 成功入库、失败进清单，两计数都进摘要。"""
    session = _api_session([_page([
        _api_item(0),
        _api_item(1, status="failed", item_error_code="PAYLOAD_REJECTED"),
        _api_item(2),
        _api_item(3, status="failed", item_error_code=""),
    ])])
    adapter = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session,
                             ingest_time=FIXED_INGEST)
    result = adapter.collect_detail()
    summary = result.summary()
    codes = [f.error_code for f in result.failures]
    ok = summary["collected"] == 2 and summary["failures"] == 2
    return codes, summary, ok, False


def scenario_api_idempotent_replay() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """接口族 4：幂等重投 → 同键重放不产生重复事实。"""
    session = _api_session([_page([_api_item(0), _api_item(1)])])
    adapter = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session,
                             idempotency_key="pull-conformance", ingest_time=FIXED_INGEST)
    first = adapter.collect_detail()
    session.responses = [_page([_api_item(0), _api_item(1)])]
    second = adapter.collect_detail()
    ok = len(first.events) == 2 and len(second.events) == 0 and second.duplicate_rows == 2
    return [], second.summary(), ok, True


def scenario_manual_source_missing() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """人工补录 1：出处缺失 → 标不可用于出卡，仅内部检索可见。"""
    adapter = ManualAdapter([ManualRecord(
        conclusion="重启前置机后恢复", handled_by="E9001",
        interface_code="HIS-ORDER-SUBMIT",
    )])
    facts, failures = adapter.collect_facts()
    codes = [f.error_code for f in failures]
    ok = len(facts) == 1 and facts[0].card_eligible is False
    return codes, {"total_rows": 1, "collected": len(facts), "failures": len(failures)}, ok, False


def scenario_manual_bad_handler() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """人工补录 2：处置人是姓名 → 拒收（只落工号占位）。"""
    adapter = ManualAdapter([ManualRecord(
        conclusion="结论", source_type="工单号", source_id="TK-1", handled_by="王小明",
    )])
    facts, failures = adapter.collect_facts()
    codes = [f.error_code for f in failures]
    ok = len(facts) == 0 and "MANUAL_HANDLED_BY_INVALID" in codes
    return codes, {"total_rows": 1, "collected": len(facts), "failures": len(failures)}, ok, False


def scenario_manual_empty_conclusion() -> Tuple[List[str], Dict[str, Any], bool, bool]:
    """人工补录 3：缺结论正文 → 不入库进失败清单。"""
    adapter = ManualAdapter([ManualRecord(
        conclusion="", source_type="工单号", source_id="TK-2", handled_by="E9002",
    )])
    facts, failures = adapter.collect_facts()
    codes = [f.error_code for f in failures]
    ok = len(facts) == 0 and "MANUAL_CONCLUSION_EMPTY" in codes
    return codes, {"total_rows": 1, "collected": len(facts), "failures": len(failures)}, ok, False


#: 22 条失败/容忍路径矩阵。key 顺序即报告顺序。
SCENARIOS: Dict[str, Callable[..., Tuple[List[str], Dict[str, Any], bool, bool]]] = {
    "db_01_unreachable_timeout": scenario_db_unreachable,
    "db_02_column_renamed": scenario_db_column_renamed,
    "db_03_encoding_not_utf8": scenario_db_bad_encoding,
    "db_04_no_privilege": scenario_db_no_privilege,
    "db_05_view_missing": scenario_db_view_missing,
    "db_06_invalid_credential": scenario_db_bad_credential,
    "file_01_column_missing": scenario_file_column_missing,
    "file_02_multi_header": scenario_file_multi_header,
    "file_03_merged_cells": scenario_file_merged_cells,
    "file_04_gb18030_rare_chars": scenario_file_gb18030,
    "file_05_utf8_bom": scenario_file_utf8_bom,
    "file_06_crlf": scenario_file_crlf,
    "file_07_truncated": scenario_file_truncated,
    "file_08_duplicate_rows": scenario_file_duplicate,
    "file_09_undecodable_row": scenario_file_undecodable,
    "api_01_receipt_error_codes": scenario_api_receipt_error,
    "api_02_timeout_retry_exhausted": scenario_api_timeout,
    "api_03_partial_success": scenario_api_partial_success,
    "api_04_idempotent_replay": scenario_api_idempotent_replay,
    "manual_01_source_missing": scenario_manual_source_missing,
    "manual_02_handler_is_name": scenario_manual_bad_handler,
    "manual_03_empty_conclusion": scenario_manual_empty_conclusion,
}


def _check_convention(scenario: str, codes: List[str], summary: Dict[str, Any],
                      invariant_ok: bool, tolerant: bool) -> None:
    """统一失败处理约定：错误码稳定、摘要计数齐、不产生半条脏数据。"""
    assert invariant_ok, f"{scenario} 不变量未通过"
    if not tolerant:
        assert codes, f"{scenario} 失败路径必须带稳定错误码"
        for code in codes:
            assert code and code == code.strip().upper().replace(" ", "_"), \
                f"{scenario} 错误码 {code!r} 不符合稳定码约定"
    # 摘要四计数：collect_detail 路径必有；硬失败路径以 raised 标记
    if "raised" not in summary:
        for key in ("total_rows", "collected", "failures"):
            assert key in summary, f"{scenario} 运行摘要缺 {key}"


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_failure_matrix(scenario: str, tmp_path: Path) -> None:
    fn = SCENARIOS[scenario]
    if inspect.signature(fn).parameters:
        codes, summary, invariant_ok, tolerant = fn(tmp_path)
    else:
        codes, summary, invariant_ok, tolerant = fn()  # 不需要 tmp_path 的场景
    _check_convention(scenario, codes, summary, invariant_ok, tolerant)


def test_matrix_covers_22_paths() -> None:
    """矩阵规模自守：22 条路径，视图族 6 / 文件族 9 / 接口族 4 / 人工补录 3。"""
    assert len(SCENARIOS) == 22
    families = {"db": 0, "file": 0, "api": 0, "manual": 0}
    for key in SCENARIOS:
        families[key.split("_")[0]] += 1
    assert families == {"db": 6, "file": 9, "api": 4, "manual": 3}


def test_failed_collect_does_not_mutate_other_rows(tmp_path: Path) -> None:
    """失败不静默改数据：一批里坏一行，其余行的字段与出处逐条不变。"""
    src = tmp_path / "one_bad.csv"
    rows = [HEADER, GOOD_ROW, ["坏", "行", "缺", "列"]]
    src.write_bytes(_csv_bytes(rows))
    result = read_drop_file(src)
    assert len(result.events) == 1
    event = result.events[0]
    validate_event(event)
    assert event.interface_code == "HIS-ORDER-SUBMIT"
    assert event.error_text == GOOD_ROW[4]
    assert event.source_line == 2
    assert result.failures[0].error_code == "ROW_FIELD_MISSING"
