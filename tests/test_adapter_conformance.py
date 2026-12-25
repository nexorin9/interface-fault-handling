"""任务 20：三 adapter 一致性 conformance。

同一份业务事实走数据库视图、文件投递、正式接口三条路，产出逐字段相等的
FaultEvent。否则取数层各自为政，字段口径随形态漂移，后续判定与检索都建在不稳口径上。

口径说明（写进报告，不藏着）：

- **业务字段严格相等**：event_time / ingest_time / interface_code / caller_system /
  raw_error_code / normalized_error_code / error_text / payload_digest /
  payload_shape / batch_date；
- **出处字段按形态各自定位**：source_ref 是形态专属定位符（视图名 / 文件名 /
  接口路径），source_line 是形态内的行序号（CSV 表头占第 1 行，视图与接口从 1 起）；
  conformance 校验三者非空、指向正确来源、序号连续，而不是要求跨形态同值
  （要求同值等于要求三条路共用一个假出处，违反 R1 的本意）；
- payload_digest 一致性单列：同一报文在三形态下算出相同摘要（实体键的基础）。
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Sequence

import pytest

from ifh.adapters.api_pull import ApiPullAdapter
from ifh.adapters.base import events_equal
from ifh.adapters.db_view import VIEW_NAME, DbViewAdapter
from ifh.adapters.file_drop import FileDropAdapter
from ifh.models import FaultEvent

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REPORT_PATH = PROJECT_ROOT / "out" / "conformance-report.json"

FIXED_INGEST = "2026-12-07T07:00:00+08:00"

#: 同一业务事实在三种形态下的等价样例（单一真源，三种渲染都从这里出）。
CANONICAL_ROWS: Sequence[Dict[str, str]] = (
    {
        "event_time": "2026-12-07T08:00:01+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "caller_system": "HIS",
        "raw_error_code": "ORA-12154",
        "error_text": "调用订单提交接口时数据库连接超时，等待 30 秒后仍未获得连接",
        "payload": '{"order_type":"OUTPATIENT","dept_code":"0301"}',
    },
    {
        "event_time": "2026-12-07T08:05:12+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "caller_system": "HIS",
        "raw_error_code": "ORA-12154",
        "error_text": "订单提交接口数据库连接超时，中间件与 HIS 数据库网络不通",
        "payload": '{"order_type":"INPATIENT","dept_code":"0302"}',
    },
    {
        "event_time": "2026-12-07T09:10:03+08:00",
        "interface_code": "LIS-REPORT-QUERY",
        "caller_system": "LIS",
        "raw_error_code": "",
        "error_text": "检验报告回传缺少必填字段 reportType，无法写入报告索引目录",
        "payload": '{"report_type":"LAB","report_id":"R-88"}',
    },
    {
        "event_time": "2026-12-07T10:00:44+08:00",
        "interface_code": "EMR-DOC-SUBMIT",
        "caller_system": "电子病历",
        "raw_error_code": "HTTP_502",
        "error_text": "Bad Gateway: upstream EMR service returned an invalid response",
        "payload": '{"doc_id":"D-1","doc_type":"COURSE"}',
    },
    {
        "event_time": "2026-12-07T11:20:18+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "caller_system": "HIS",
        "raw_error_code": "ORA-01017",
        "error_text": "用户名/口令无效，请核对只读服务账号口令轮换记录",
        "payload": '{"order_type":"OUTPATIENT","dept_code":"0301"}',
    },
    {
        "event_time": "2026-12-07T13:40:55+08:00",
        "interface_code": "RIS-IMAGE-UPLOAD",
        "caller_system": "影像",
        "raw_error_code": "SocketTimeoutException",
        "error_text": "影像上传连接池耗尽，获取连接等待超时",
        "payload": '{"study_id":"S-9","modality":"CT"}',
    },
    {
        "event_time": "2026-12-07T15:02:31+08:00",
        "interface_code": "LIS-REPORT-QUERY",
        "caller_system": "LIS",
        "raw_error_code": "ORA-00020",
        "error_text": "最大连接数已达到，请释放会话后重试",
        "payload": '{"report_type":"RADIOLOGY","report_id":"R-89"}',
    },
    {
        "event_time": "2026-12-07T16:33:09+08:00",
        "interface_code": "EMR-DOC-SUBMIT",
        "caller_system": "电子病历",
        "raw_error_code": "",
        "error_text": "病历提交接口锁等待超时，事务回滚，请错峰重试",
        "payload": '{"doc_id":"D-2","doc_type":"ADMISSION"}',
    },
)

#: 严格相等的业务字段（出处字段另按形态定位校验）。
COMPARE_FIELDS = (
    "event_time", "ingest_time", "interface_code", "caller_system",
    "raw_error_code", "normalized_error_code", "error_text",
    "payload_digest", "payload_shape", "batch_date",
)


def _csv_path(tmp_path: Path) -> Path:
    """把规范行渲染成 CSV（UTF-8 BOM + CRLF，中文列名——现场写法之一）。

    用 csv.writer 落盘：报文里的 ASCII 逗号必须按 CSV 规则加引号，
    手拼字符串会把报文字段劈成多列。
    """
    src = tmp_path / "conformance_8rows.csv"
    header = ["日志时间", "接口编码", "调用方系统", "错误码", "错误描述", "请求报文"]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(header)
    for row in CANONICAL_ROWS:
        writer.writerow([
            row["event_time"], row["interface_code"], row["caller_system"],
            row["raw_error_code"], row["error_text"], row["payload"],
        ])
    src.write_bytes(b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"))
    return src


def _view_connection(tmp_path: Path):
    """把规范行渲染成视图行（DB-API 替身，仅测试数据层）。"""
    from test_adapter_db_view import FakeConnection

    description = ["EVENT_TIME", "INTERFACE_CODE", "CALLER_SYSTEM", "RAW_ERROR_CODE",
                   "ERROR_TEXT", "PAYLOAD"]
    rows = [
        (row["event_time"], row["interface_code"], row["caller_system"],
         row["raw_error_code"], row["error_text"], row["payload"])
        for row in CANONICAL_ROWS
    ]
    return FakeConnection(description=description, rows=rows)


def _api_session():
    """把规范行渲染成接口 JSON 回执（2 页 × 4 条，走分页）。"""
    from test_adapter_api_pull import FakeSession

    items = [
        {
            "event_time": row["event_time"],
            "interface_code": row["interface_code"],
            "caller_system": row["caller_system"],
            "error_code": row["raw_error_code"],
            "error_text": row["error_text"],
            "payload": row["payload"],
        }
        for row in CANONICAL_ROWS
    ]
    pages = [
        {
            "receipt": {"code": "0", "message": "success", "request_id": "req-c1"},
            "data": {"items": items[:4], "next_cursor": "cur-2", "has_more": True},
        },
        {
            "receipt": {"code": "0", "message": "success", "request_id": "req-c2"},
            "data": {"items": items[4:], "next_cursor": "", "has_more": False},
        },
    ]
    return FakeSession(pages)


def _collect_all(tmp_path: Path):
    csv_events = FileDropAdapter(_csv_path(tmp_path), ingest_time=FIXED_INGEST).collect()
    view_events = DbViewAdapter(
        connect_factory=lambda: _view_connection(tmp_path), ingest_time=FIXED_INGEST,
    ).collect()
    api_events = ApiPullAdapter(
        endpoint="https://esb.internal/api/errors", session=_api_session(),
        ingest_time=FIXED_INGEST,
    ).collect()
    return csv_events, view_events, api_events


def _first_diff_report(left: FaultEvent, right: FaultEvent, diffs: List[str]) -> str:
    """比对失败时给出首个不一致字段与两侧取值（当场定位口径差异）。"""
    name = diffs[0]
    return f"首个不一致字段 {name!r}：{getattr(left, name)!r} != {getattr(right, name)!r}"


def test_three_adapters_produce_equal_events(tmp_path):
    """三 adapter 各产出 8 条 FaultEvent，业务字段逐字段相等。"""
    csv_events, view_events, api_events = _collect_all(tmp_path)
    assert len(csv_events) == 8
    assert len(view_events) == 8
    assert len(api_events) == 8

    for pair_name, (left, right) in {
        "file_drop vs db_view": (csv_events, view_events),
        "file_drop vs api_pull": (csv_events, api_events),
        "db_view vs api_pull": (view_events, api_events),
    }.items():
        for i, (l, r) in enumerate(zip(left, right)):
            diffs = events_equal(l, r, COMPARE_FIELDS)
            assert not diffs, f"[{pair_name}] 第 {i} 条不一致：{_first_diff_report(l, r, diffs)}"


def test_payload_digest_consistent_across_forms(tmp_path):
    """同一报文在三形态下算出相同摘要（实体键 interface_code+payload_digest 的基础）。"""
    csv_events, view_events, api_events = _collect_all(tmp_path)
    for i in range(8):
        digests = {csv_events[i].payload_digest, view_events[i].payload_digest,
                   api_events[i].payload_digest}
        assert len(digests) == 1, f"第 {i} 条摘要跨形态不一致：{digests}"
        # 摘要确实来自同一份报文内容
        assert csv_events[i].payload_digest == view_events[i].payload_digest


def test_source_locators_are_form_specific_and_correct(tmp_path):
    """出处字段：source_ref 指向各自形态来源，source_line 形态内连续可回指。"""
    csv_events, view_events, api_events = _collect_all(tmp_path)
    for i, event in enumerate(csv_events):
        assert event.source_ref == "conformance_8rows.csv"
        assert event.source_line == i + 2  # CSV 表头占第 1 行
        assert event.source_kind == "file_drop"
    for i, event in enumerate(view_events):
        assert event.source_ref == VIEW_NAME
        assert event.source_line == i + 1
        assert event.source_kind == "db_view"
    for i, event in enumerate(api_events):
        assert event.source_ref == "https://esb.internal/api/errors"
        assert event.source_line == i + 1
        assert event.source_kind == "api_pull"


def test_conformance_report_written(tmp_path):
    """跑一次把三形态字段差异表落 out/conformance-report.json。"""
    csv_events, view_events, api_events = _collect_all(tmp_path)
    forms = {"file_drop": csv_events, "db_view": view_events, "api_pull": api_events}
    report: Dict[str, Any] = {
        "canonical_rows": len(CANONICAL_ROWS),
        "compare_fields": list(COMPARE_FIELDS),
        "locator_policy": "source_ref/source_line 为形态专属定位符，校验非空与指向正确，不要求跨形态同值",
        "forms": {},
        "diffs": [],
    }
    names = list(forms)
    for a in range(len(names)):
        for b in range(a + 1, len(names)):
            left_form, right_form = names[a], names[b]
            for i, (l, r) in enumerate(zip(forms[left_form], forms[right_form])):
                diffs = events_equal(l, r, COMPARE_FIELDS)
                if diffs:
                    report["diffs"].append({
                        "pair": f"{left_form} vs {right_form}", "row": i,
                        "fields": diffs, "first": _first_diff_report(l, r, diffs),
                    })
    for name, events in forms.items():
        report["forms"][name] = {
            "count": len(events),
            "sample_digests": [e.payload_digest for e in events[:3]],
            "locator_examples": [
                {"source_ref": e.source_ref, "source_line": e.source_line} for e in events[:2]
            ],
        }
    report["verdict"] = "PASS" if not report["diffs"] else "FAIL"
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert report["verdict"] == "PASS"
    assert REPORT_PATH.is_file()