"""任务 17：Oracle 只读视图 adapter 测试。

本环境未安装 oracledb 驱动，连接工厂注入 DB-API 风格替身
（仅测试数据层，不是最终对接方式）；生产路径的薄驱动 + 环境变量凭据
由 ``_default_connect_factory`` 承载，本测试覆盖其凭据缺失与口令不落日志两条纪律。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, List, Optional, Sequence, Tuple

import pytest

from ifh.adapters.base import AdapterError, SourceAdapter
from ifh.adapters.db_view import (
    ENV_DSN,
    ENV_PASSWORD,
    ENV_USER,
    FETCH_SQL,
    PROBE_SQL,
    VIEW_COLUMNS,
    VIEW_NAME,
    DbViewAdapter,
    _assert_select_only,
    _default_connect_factory,
    _read_credentials,
)

_CST = timezone(timedelta(hours=8))
DESCRIPTION = ["EVENT_TIME", "INTERFACE_CODE", "CALLER_SYSTEM", "RAW_ERROR_CODE", "ERROR_TEXT", "PAYLOAD"]

FIVE_ROWS = [
    ("2026-12-05T08:00:01+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-12154",
     "调用订单提交接口时数据库连接超时", '{"order_type":"OUTPATIENT"}'),
    (datetime(2026, 12, 5, 9, 5, 12, tzinfo=_CST), "HIS-ORDER-SUBMIT", "HIS", "ORA-12154",
     "订单提交接口数据库连接超时，等待 30 秒后仍未获得连接", '{"order_type":"INPATIENT"}'),
    ("2026-12-05T10:10:03+08:00", "LIS-REPORT-QUERY", "LIS", "",
     "检验报告回传缺少必填字段 reportType", '{"report_type":"LAB"}'),
    ("2026-12-05T11:00:44+08:00", "EMR-DOC-SUBMIT", "电子病历", "HTTP_502",
     "Bad Gateway: upstream returned an invalid response", '{"doc_id":"D-1"}'),
    ("2026-12-05T12:20:18+08:00", "RIS-IMAGE-UPLOAD", "影像", "SocketTimeoutException",
     "影像上传连接池耗尽，获取连接等待超时", '{"study_id":"S-9"}'),
]


class FakeCursor:
    def __init__(self, conn: "FakeConnection") -> None:
        self.conn = conn

    @property
    def description(self) -> List[Tuple[str, ...]]:
        if self.conn.probe_exc is not None:
            raise self.conn.probe_exc
        return [(name,) for name in self.conn.description]

    def execute(self, sql: str, params: Optional[dict] = None) -> None:
        self.conn.executed.append((sql, params))
        is_probe = sql.strip() == PROBE_SQL
        if is_probe and self.conn.probe_exc is not None:
            raise self.conn.probe_exc
        if not is_probe and self.conn.fetch_exc is not None:
            raise self.conn.fetch_exc

    def fetchall(self) -> Sequence[Any]:
        return list(self.conn.rows)

    def close(self) -> None:
        pass


class FakeConnection:
    def __init__(
        self,
        *,
        description: Optional[Sequence[str]] = None,
        rows: Optional[Sequence[Sequence[Any]]] = None,
        probe_exc: Optional[Exception] = None,
        fetch_exc: Optional[Exception] = None,
    ) -> None:
        self.description = list(description) if description is not None else DESCRIPTION
        self.rows = list(rows) if rows is not None else []
        self.probe_exc = probe_exc
        self.fetch_exc = fetch_exc
        self.executed: List[Tuple[str, Optional[dict]]] = []
        self.closed = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def close(self) -> None:
        self.closed = True


def _adapter_with(conn: FakeConnection, **kwargs) -> DbViewAdapter:
    return DbViewAdapter(connect_factory=lambda: conn, **kwargs)


# ------------------------------------------------------------------ 正常路径


def test_normal_read_five_rows():
    """正常读取 5 行：产出 5 条 FaultEvent，出处指向视图名 + 批内行号。"""
    conn = FakeConnection(rows=FIVE_ROWS)
    adapter = _adapter_with(conn)
    assert isinstance(adapter, SourceAdapter)
    events = adapter.collect()
    assert len(events) == 5
    assert adapter.collect_detail().extra["collect_state"] == "已采到"
    for event in events:
        assert event.source_ref == VIEW_NAME
        assert event.source_line >= 1
        assert event.interface_code
        assert event.payload_digest
    # datetime 行与 ISO 字符串行都归一到带时区 ISO8601
    assert events[1].event_time.startswith("2026-12-05T09:05:12")
    assert "+08:00" in events[1].event_time
    # 错误码标准化：ORA-12154 → CONN_TIMEOUT；缺码行由文案派生
    assert events[0].normalized_error_code == "CONN_TIMEOUT"
    assert events[2].normalized_error_code  # 由「缺少必填字段」派生
    # 报文只落摘要与形状，不落原文
    assert len(events[0].payload_digest) == 16
    assert "order_type" in events[0].payload_shape


def test_only_select_statements_reached_the_driver():
    """只读闸： adapter 实际发出的语句全部是 SELECT，且走绑定变量。"""
    conn = FakeConnection(rows=FIVE_ROWS)
    _adapter_with(conn).collect()
    assert conn.executed, "应有语句发出"
    for sql, params in conn.executed:
        assert sql.strip().upper().startswith("SELECT"), sql
    fetch_calls = [(sql, params) for sql, params in conn.executed if sql.strip() == FETCH_SQL]
    assert fetch_calls and fetch_calls[0][1] is not None
    assert "last_seen" in fetch_calls[0][1]


def test_non_select_statement_rejected_at_client_layer():
    """非 SELECT 语句在客户端层被拒（任务 17 step 3 的测试断言）。"""
    with pytest.raises(AdapterError) as exc_info:
        _assert_select_only("UPDATE v_esb_interface_error_log SET X = 1")
    assert exc_info.value.error_code == "STATEMENT_NOT_SELECT"
    with pytest.raises(AdapterError):
        _assert_select_only("DELETE FROM v_esb_interface_error_log")
    # WITH ... SELECT 属于只读查询，放行
    _assert_select_only("WITH t AS (SELECT 1 AS X FROM dual) SELECT * FROM t")


def test_incremental_cursor_advances_and_is_bound():
    """增量拉取：last_seen 作为绑定变量传入；采集成功后游标推进到本批最大 event_time。"""
    conn = FakeConnection(rows=FIVE_ROWS)
    adapter = _adapter_with(conn, last_seen="2026-12-04T00:00:00+08:00")
    adapter.collect()
    fetch_params = [params for sql, params in conn.executed if sql.strip() == FETCH_SQL][0]
    assert fetch_params["last_seen"] == "2026-12-04T00:00:00+08:00"
    assert adapter.last_seen == "2026-12-05T12:20:18+08:00"


# ------------------------------------------------------------------ 失败路径


def test_view_not_found_reports_explicitly():
    """视图不存在（ORA-00942）→ VIEW_NOT_FOUND，不静默。"""
    conn = FakeConnection(probe_exc=RuntimeError("ORA-00942: table or view does not exist"))
    with pytest.raises(AdapterError) as exc_info:
        _adapter_with(conn).collect()
    assert exc_info.value.error_code == "VIEW_NOT_FOUND"


def test_column_rename_reports_missing_column_name():
    """列改名：缺列明确报列名（EVENT_TIME 被改名为 LOG_TIME 的场景）。"""
    renamed = ["LOG_TIME", "INTERFACE_CODE", "CALLER_SYSTEM", "RAW_ERROR_CODE", "ERROR_TEXT", "PAYLOAD"]
    conn = FakeConnection(description=renamed, rows=[])
    with pytest.raises(AdapterError) as exc_info:
        _adapter_with(conn).collect()
    assert exc_info.value.error_code == "COLUMN_MISSING"
    assert "EVENT_TIME" in exc_info.value.message


def test_no_privilege_reports_auth_error():
    """只读账号无权限（ORA-01031）→ AUTH_NO_PRIVILEGE。"""
    conn = FakeConnection(probe_exc=RuntimeError("ORA-01031: insufficient privileges"))
    with pytest.raises(AdapterError) as exc_info:
        _adapter_with(conn).collect()
    assert exc_info.value.error_code == "AUTH_NO_PRIVILEGE"


def test_invalid_credential_not_reported_as_no_history():
    """凭据无效（ORA-01017）报「凭据无效」，不得报成「无历史」（R8）。"""
    conn = FakeConnection(probe_exc=RuntimeError("ORA-01017: invalid username/password; logon denied"))
    with pytest.raises(AdapterError) as exc_info:
        _adapter_with(conn).collect()
    assert exc_info.value.error_code == "AUTH_INVALID_CREDENTIAL"
    assert "凭据无效" in exc_info.value.message


def test_timeout_degrades_to_collect_interrupted():
    """连接超时：降级为「采集中断」（可重试），不抛错报废、不显示「首次出现」。"""
    conn = FakeConnection(fetch_exc=RuntimeError("DPY-4011: TCP CONNECTION TIMEOUT TO HOST"))
    result = _adapter_with(conn).collect_detail()
    assert result.extra["collect_state"] == "采集中断"
    assert result.failures[0].error_code == "CONNECTION_TIMEOUT"
    assert len(result.events) == 0


def test_connection_reset_degrades_to_interrupted():
    """连接被重置同样降级为「采集中断」。"""
    conn = FakeConnection(fetch_exc=RuntimeError("DPI-1076: connection reset by peer"))
    result = _adapter_with(conn).collect_detail()
    assert result.extra["collect_state"] == "采集中断"
    assert result.failures[0].error_code == "CONNECTION_RESET"


def test_undecodable_row_marked_without_dropping_others():
    """编码非 UTF-8 且 GB18030 也解不出的行：标不可解析，其余行照常入库。"""
    bad_payload = b"\xff\xfe\x89\x20"  # \xff 超出 GB18030 首字节范围，UTF-8 也不合法
    rows = list(FIVE_ROWS)
    rows[2] = (rows[2][0], rows[2][1], rows[2][2], rows[2][3], bad_payload, rows[2][5])
    conn = FakeConnection(rows=rows)
    result = _adapter_with(conn).collect_detail()
    assert len(result.events) == 4
    assert result.failure_count == 1
    assert result.failures[0].error_code == "ROW_UNDECODABLE"


def test_missing_credentials_raise_with_guidance(monkeypatch):
    """凭据位缺失：启动即报错并给出配置指引，不静默跳过。"""
    for name in (ENV_DSN, ENV_USER, ENV_PASSWORD):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(AdapterError) as exc_info:
        _read_credentials()
    assert exc_info.value.error_code == "AUTH_CONFIG_MISSING"
    assert ENV_DSN in exc_info.value.message
    assert ENV_PASSWORD in exc_info.value.message


def test_password_never_enters_logs_or_exception(monkeypatch, caplog):
    """口令不进日志、不进异常消息（任务 17 step 2 的纪律）。"""
    secret = "S3cr3t-Do-Not-Log-9f2a"
    monkeypatch.setenv(ENV_DSN, "hos-esb-db:1521/ORCLPDB")
    monkeypatch.setenv(ENV_USER, "ESB_RO")
    monkeypatch.setenv(ENV_PASSWORD, secret)

    def exploding_factory() -> Any:
        raise RuntimeError("ORA-01017: invalid username/password; logon denied")

    caplog.set_level(logging.DEBUG, logger="ifh.adapters.db_view")
    adapter = DbViewAdapter(connect_factory=exploding_factory)
    with pytest.raises(AdapterError) as exc_info:
        adapter.collect()
    assert secret not in str(exc_info.value)
    assert secret not in caplog.text
    # describe() 只报「是否配置」，不报值
    info = adapter.describe()
    assert info["credentials"][ENV_PASSWORD] is True
    assert secret not in repr(info)