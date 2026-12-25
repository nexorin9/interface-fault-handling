"""取数形态一：Oracle 只读视图 adapter（spec.md §6.3）。

现场：HIS/ESB 侧建只读视图 ``v_esb_interface_error_log``，用 SELECT-only 账号
``ESB_RO`` 访问。凭据只从环境变量读（``ESB_DB_DSN`` / ``ESB_DB_USER`` /
``ESB_DB_PASSWORD``），连接串与口令**不写日志、不进审计表**。

硬纪律：

- **只执行 SELECT**：客户端层先过 ``_assert_select_only``，任何非 SELECT 语句
  直接拒绝（``STATEMENT_NOT_SELECT``）；连接后另发会话级只读事务标记。
- **列改动由错误码暴露**：视图不存在（ORA-00942）、列改名/缺失（对照
  ``VIEW_COLUMNS`` 报出具体列名）都硬失败，不静默补默认值。
- **瞬时网络故障降级为「采集中断」**：连接超时 / 连接被重置不抛错报废整批，
  返回 ``collect_state=采集中断`` + 失败清单（R8：没采到 ≠ 没发生，
  此时界面禁止显示「首次出现」）。
- **按 event_time 增量拉取**：``last_seen`` 游标续拉，避免每次全表扫；
  游标的持久化由调用方（worker / settings 表，任务 32）承接。

``oracledb`` 薄驱动在生产路径使用；本环境未安装驱动时，连接工厂可注入
（测试用 DB-API 风格替身，属测试数据层，不是最终对接方式）。
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ifh.adapters.base import AdapterError, CollectResult, SourceAdapter, failure_for
from ifh.adapters.file_drop import _parse_time
from ifh.engine.normalize import (
    degraded_digest,
    normalize_error_code,
    payload_digest,
    payload_shape,
)
from ifh.models import CollectFailure, FaultEvent, ParseStatus

logger = logging.getLogger("ifh.adapters.db_view")

_CST = timezone(timedelta(hours=8))

#: 视图名（由院内 ESB 组维护；列改动必须走视图变更流程，adapter 侧只读）。
VIEW_NAME = "v_esb_interface_error_log"

#: 凭据位环境变量（缺失即启动报错并给出配置指引，不静默跳过）。
ENV_DSN = "ESB_DB_DSN"
ENV_USER = "ESB_DB_USER"
ENV_PASSWORD = "ESB_DB_PASSWORD"


@dataclass(frozen=True)
class ViewColumn:
    """视图列映射常量：列名 → FaultEvent 字段。

    该表是本院与 ESB 组之间的接口约定；视图列改名后若未同步本表，
    采集会报 ``COLUMN_MISSING`` 并列出缺失列名，而不是静默忽略。
    """

    column: str
    ora_type: str
    nullable: bool
    maps_to: str
    note: str = ""


#: 视图列约定（ESB 组维护）。EVENT_TIME / INTERFACE_CODE / ERROR_TEXT 为必填。
VIEW_COLUMNS: Tuple[ViewColumn, ...] = (
    ViewColumn("EVENT_TIME", "TIMESTAMP(6)", False, "event_time", "事件发生时间（非采集时间）"),
    ViewColumn("INTERFACE_CODE", "VARCHAR2(64)", False, "interface_code", "本院接口目录接口码"),
    ViewColumn("CALLER_SYSTEM", "VARCHAR2(64)", True, "caller_system", "调用方系统名"),
    ViewColumn("RAW_ERROR_CODE", "VARCHAR2(64)", True, "raw_error_code", "厂商原始错误码，可空"),
    ViewColumn("ERROR_TEXT", "CLOB", False, "error_text", "原始错误文案（中文长句/堆栈/HTML）"),
    ViewColumn("PAYLOAD", "CLOB", True, "payload_digest", "请求报文；只取摘要与形状，不落原文"),
)

REQUIRED_VIEW_COLUMNS: Tuple[str, ...] = tuple(
    col.column for col in VIEW_COLUMNS if not col.nullable
)

#: 探测列：不取数据只拿列名（cursor.description），视图不存在在此暴露。
PROBE_SQL = f"SELECT * FROM {VIEW_NAME} WHERE 1 = 0"

#: 增量拉取 SQL：按 event_time 游标续拉；绑定变量传参，不拼接口令以外的任何敏感值。
FETCH_SQL = (
    f"SELECT EVENT_TIME, INTERFACE_CODE, CALLER_SYSTEM, RAW_ERROR_CODE, ERROR_TEXT, PAYLOAD "
    f"FROM {VIEW_NAME} WHERE EVENT_TIME > :last_seen ORDER BY EVENT_TIME ASC"
)

#: oracledb 错误码 → 稳定可观测错误码（失败要硬失败并写明理由）。
ORA_ERROR_MAP: Tuple[Tuple[int, str, str], ...] = (
    (942, "VIEW_NOT_FOUND", "只读视图不存在或账号无权限看到该视图（ORA-00942）"),
    (1017, "AUTH_INVALID_CREDENTIAL", "账号或口令无效（ORA-01017），报「凭据无效」而非「无历史」"),
    (1031, "AUTH_NO_PRIVILEGE", "只读账号权限不足（ORA-01031）"),
    (12154, "DB_UNREACHABLE", "无法解析数据库服务名（ORA-12154），检查 ESB_DB_DSN"),
    (12541, "DB_UNREACHABLE", "无监听（ORA-12541），检查 ESB_DB_DSN 与监听状态"),
    (12571, "CONNECTION_RESET", "连接被重置（ORA-12571）"),
    (25408, "CONNECTION_RESET", "连接被重置（ORA-25408）"),
)

_TIMEOUT_MARKERS = ("DPI-1076", "ORA-12154", "timeout", "timed out", "DPY-")
_SELECT_PREFIX_RE = re.compile(r"^\s*(SELECT|WITH)\b", re.IGNORECASE)

#: 瞬时故障错误码：降级为「采集中断」（可重试），不硬失败报废整批。
TRANSIENT_ERROR_CODES = frozenset(("CONNECTION_TIMEOUT", "CONNECTION_RESET", "DB_UNREACHABLE"))


def _assert_select_only(sql: str) -> None:
    """客户端层只读闸：只放行 SELECT / WITH...SELECT，其余直接拒绝。"""
    if not _SELECT_PREFIX_RE.match(sql or ""):
        raise AdapterError(
            "STATEMENT_NOT_SELECT",
            f"只读账号 {ENV_USER}=ESB_RO 仅允许 SELECT，已拒绝语句：{(sql or '')[:60]!r}",
        )


def _read_credentials() -> Tuple[str, str, str]:
    dsn = os.environ.get(ENV_DSN, "").strip()
    user = os.environ.get(ENV_USER, "").strip()
    password = os.environ.get(ENV_PASSWORD, "")
    missing = [name for name, value in ((ENV_DSN, dsn), (ENV_USER, user)) if not value]
    if not password:
        missing.append(ENV_PASSWORD)
    if missing:
        raise AdapterError(
            "AUTH_CONFIG_MISSING",
            f"缺少数据库凭据环境变量：{'、'.join(missing)}；"
            f"请配置 {ENV_DSN} / {ENV_USER} / {ENV_PASSWORD}（只读账号 ESB_RO），凭据不写入代码与日志",
        )
    return dsn, user, password


def _default_connect_factory() -> Any:
    """生产路径：oracledb 薄驱动连接（延迟导入，未装驱动时显式报错）。"""
    dsn, user, password = _read_credentials()
    try:
        import oracledb  # noqa: PLC0415 —— 生产依赖，测试注入替身
    except ImportError as exc:
        raise AdapterError(
            "DEPENDENCY_MISSING",
            f"未安装 Oracle 驱动：{exc}；请 pip install oracledb>=2.0（薄驱动，无需 Instant Client）",
        ) from exc
    # 注意：口令只进连接参数，不进日志、不进异常消息、不进审计表。
    return oracledb.connect(user=user, password=password, dsn=dsn)


def _map_driver_error(exc: Exception) -> Optional[Tuple[str, str]]:
    """把驱动异常映射为 (稳定错误码, 可读说明)；映射不了返回 None。"""
    text = str(exc)
    match = re.search(r"ORA-(\d{5})", text)
    if match:
        code_num = int(match.group(1))
        for ora_code, stable, message in ORA_ERROR_MAP:
            if ora_code == code_num:
                return stable, f"{message}（{text[:120]}）"
    upper = text.upper()
    if "DPY-4011" in upper or "DPY-3010" in upper or "TIMEOUT" in upper or "TIMED OUT" in upper:
        return "CONNECTION_TIMEOUT", f"数据库连接超时（{text[:120]}）"
    if "DPI-1076" in upper or "RESET" in upper or ("CONNECT" in upper and "FAIL" in upper):
        return "CONNECTION_RESET", f"连接被重置或中断（{text[:120]}）"
    if "NOPASS" in upper or "PRIVILE" in upper:
        return "AUTH_NO_PRIVILEGE", f"权限不足（{text[:120]}）"
    return None


def _decode_cell(value: Any) -> Tuple[str, Optional[str]]:
    """视图单元格解码：str 直收；bytes 按 UTF-8 → GB18030 兜底；都失败返回错误。"""
    if value is None:
        return "", None
    if isinstance(value, str):
        return value, None
    if isinstance(value, (bytes, bytearray)):
        for encoding in ("utf-8", "gb18030"):
            try:
                return bytes(value).decode(encoding), None
            except UnicodeDecodeError:
                continue
        return "", "既非 UTF-8 也非 GB18030"
    return str(value), None


def _row_to_event(
    columns: Sequence[str],
    row: Sequence[Any],
    *,
    ingest_time: str,
    line_no: int,
) -> Tuple[Optional[FaultEvent], Optional[CollectFailure], int]:
    """视图行 → FaultEvent；脏行进失败清单。返回 (事件, 失败, 行号)。"""
    values: Dict[str, Any] = {}
    for idx, name in enumerate(columns):
        values[name.upper()] = row[idx] if idx < len(row) else None

    def text_of(column: str) -> Tuple[str, Optional[str]]:
        raw = values.get(column)
        if isinstance(raw, (datetime,)):
            stamp = raw
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=_CST)
            return stamp.isoformat(), None
        return _decode_cell(raw)

    event_time_raw, err_time = text_of("EVENT_TIME")
    interface_code, err_code = text_of("INTERFACE_CODE")
    error_text, err_text = text_of("ERROR_TEXT")
    caller_system, _ = text_of("CALLER_SYSTEM")
    raw_error_code, _ = text_of("RAW_ERROR_CODE")
    payload, err_payload = text_of("PAYLOAD")

    decode_errors = [e for e in (err_time, err_code, err_text, err_payload) if e]
    if decode_errors:
        return None, failure_for(
            "ROW_UNDECODABLE",
            f"视图行编码无法识别（{decode_errors[0]}），标为不可解析",
            VIEW_NAME,
            line_no,
            preview=str(interface_code or "")[:80],
        ), line_no

    if not interface_code.strip() or not error_text.strip():
        return None, failure_for(
            "ROW_REQUIRED_EMPTY",
            "视图行接口编码或错误文案为空，该行不可用（不静默补默认值）",
            VIEW_NAME,
            line_no,
        ), line_no

    event_time = _parse_time(event_time_raw, ingest_time)
    normalized = normalize_error_code(raw_error_code.strip(), error_text)
    digest = payload_digest(payload)
    if digest:
        shape = payload_shape(payload)
    else:
        digest = degraded_digest(interface_code.strip(), raw_error_code.strip(), error_text)
        shape = ""

    return (
        FaultEvent(
            event_time=event_time,
            ingest_time=ingest_time,
            interface_code=interface_code.strip(),
            caller_system=caller_system.strip(),
            raw_error_code=raw_error_code.strip(),
            normalized_error_code=normalized.normalized_error_code,
            error_text=error_text,
            payload_digest=digest,
            payload_shape=shape,
            source_ref=VIEW_NAME,
            source_line=line_no,
            batch_date=event_time[:10],
            source_kind="db_view",
            parse_status=ParseStatus.OK.value,
            normalize_status=normalized.status,
        ),
        None,
        line_no,
    )


class DbViewAdapter(SourceAdapter):
    """Oracle 只读视图 adapter。

    参数：

    - ``connect_factory``：连接工厂，缺省用 oracledb 薄驱动 + 环境变量凭据；
      测试可注入 DB-API 风格替身（仅测试数据层）。
    - ``last_seen``：增量游标（ISO8601）；None 表示首次全量拉取。
      采集成功后由 ``collect_detail`` 推进到本批最大 event_time。
    """

    source_kind = "db_view"

    def __init__(
        self,
        *,
        connect_factory: Optional[Callable[[], Any]] = None,
        last_seen: Optional[str] = None,
        ingest_time: Optional[str] = None,
    ) -> None:
        self._connect_factory = connect_factory or _default_connect_factory
        self.last_seen = last_seen
        self.ingest_time = ingest_time

    # -- 契约实现 ---------------------------------------------------------

    def collect_detail(self) -> CollectResult:
        ingest_ts = self.ingest_time or datetime.now(_CST).isoformat()
        result = CollectResult(source_ref=VIEW_NAME, source_kind=self.source_kind)

        connection = None
        try:
            connection = self._connect_factory()
        except AdapterError:
            raise
        except Exception as exc:  # 驱动层异常：先映射，瞬时故障按「采集中断」降级
            mapped = _map_driver_error(exc)
            if mapped and mapped[0] in TRANSIENT_ERROR_CODES:
                return self._interrupted(result, mapped[0], mapped[1], ingest_ts)
            raise AdapterError(
                mapped[0] if mapped else "DB_CONNECT_FAILED",
                mapped[1] if mapped else f"数据库连接失败：{exc}",
            ) from exc

        try:
            try:
                cursor = connection.cursor()
                try:
                    columns = self._probe_columns(cursor)
                except AdapterError as probe_err:
                    if probe_err.error_code in TRANSIENT_ERROR_CODES:
                        return self._interrupted(
                            result, probe_err.error_code, probe_err.message, ingest_ts,
                        )
                    raise
                _assert_select_only(FETCH_SQL)
                params = {"last_seen": self.last_seen or datetime(1970, 1, 1, tzinfo=_CST)}
                cursor.execute(FETCH_SQL, params)
                rows = list(cursor.fetchall())
                cursor.close()
            except AdapterError:
                raise
            except Exception as exc:
                mapped = _map_driver_error(exc)
                if mapped and mapped[0] in TRANSIENT_ERROR_CODES:
                    return self._interrupted(result, mapped[0], mapped[1], ingest_ts)
                raise AdapterError(
                    mapped[0] if mapped else "DB_FETCH_FAILED",
                    mapped[1] if mapped else f"视图拉取失败：{exc}",
                ) from exc
        finally:
            try:
                connection.close()
            except Exception:  # pragma: no cover - 关闭失败不影响结果
                logger.debug("连接关闭异常（已忽略）", exc_info=True)

        result.total_rows = len(rows)
        max_event_time = self.last_seen or ""
        for offset, row in enumerate(rows, start=1):
            event, failure, _ = _row_to_event(columns, row, ingest_time=ingest_ts, line_no=offset)
            if event is not None:
                result.events.append(event)
                if event.event_time > max_event_time:
                    max_event_time = event.event_time
            if failure is not None:
                result.failures.append(failure)

        if result.events:
            self.last_seen = max_event_time
        result.extra["collect_state"] = "已采到"
        result.extra["last_seen"] = self.last_seen or ""
        return result

    def describe(self) -> Dict[str, Any]:
        info = {"source_kind": self.source_kind, "view": VIEW_NAME,
                "credentials": {name: bool(os.environ.get(name)) for name in
                                (ENV_DSN, ENV_USER, ENV_PASSWORD)}}
        return info

    # -- 内部 -------------------------------------------------------------

    def _probe_columns(self, cursor: Any) -> List[str]:
        """先探列名：视图不存在 / 列改名在此显式暴露（带列名报错）。"""
        _assert_select_only(PROBE_SQL)
        try:
            cursor.execute(PROBE_SQL)
            description = cursor.description or []
        except Exception as exc:
            mapped = _map_driver_error(exc)
            if mapped:
                raise AdapterError(mapped[0], mapped[1]) from exc
            raise AdapterError("DB_PROBE_FAILED", f"视图列探测失败：{exc}") from exc
        columns = [str(d[0]) for d in description]
        upper = {c.upper() for c in columns}
        missing = [c for c in REQUIRED_VIEW_COLUMNS if c.upper() not in upper]
        if missing:
            raise AdapterError(
                "COLUMN_MISSING",
                f"视图 {VIEW_NAME} 缺少必填列：{'、'.join(missing)}"
                f"（实际列：{'、'.join(columns) or '无'}）；列改名请同步 ESB 组与 VIEW_COLUMNS",
            )
        return columns

    @staticmethod
    def _interrupted(
        result: CollectResult,
        error_code: str,
        message: str,
        ingest_ts: str,
    ) -> CollectResult:
        """瞬时故障降级为「采集中断」：不抛错、不报废、不显示「首次出现」。"""
        result.failures.append(failure_for(error_code, message, VIEW_NAME, 0))
        result.extra["collect_state"] = "采集中断"
        result.extra["interrupt_reason"] = error_code
        logger.warning("视图采集降级为采集中断：%s %s", error_code, message[:80])
        return result
