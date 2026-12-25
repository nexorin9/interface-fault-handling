"""取数形态三：正式接口与前置机 adapter（spec.md §6.3）。

现场：厂商 SDK 查询接口、ESB 管理端 REST、医保前置机回执，按页拉取。
本 adapter 的对接契约（真实协议边界，凭据与端点从配置/环境变量读）：

- ``GET/POST {endpoint}``，分页参数 ``page`` / ``cursor`` 透传；
- 单页上限 500 条（``page_size`` 超过即钳制，防厂商回超量拖垮本机）；
- 回执信封 ``{"receipt": {"code", "message", "request_id"}, "data": {"items", "next_cursor", "has_more"}}``；
- 回执错误码映射为稳定可观测码；**未知回执码保留原码并标 vendor_unknown，不猜语义**；
- 部分成功：同批内成功条目进事实层、失败条目进失败清单，两者计数都进运行摘要；
- 超时与重试：连接超时 5s、总超时 30s；429 与 5xx 指数退避重试 ≤2 次；
  **重投必须带原幂等键**（``Idempotency-Key`` 头，键在重试间不变）；
- 幂等重投不重复：同幂等键下按 ``(payload_digest, event_time)`` 本地去重，
  服务端若重放同一回执，客户端不产生第二份事件。

``requests`` 为生产 HTTP 客户端；测试注入会话替身（仅测试数据层）。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ifh.adapters.base import AdapterError, CollectResult, SourceAdapter, failure_for
from ifh.adapters.file_drop import _parse_time
from ifh.engine.normalize import (
    degraded_digest,
    normalize_error_code,
    payload_digest,
    payload_shape,
)
from ifh.models import FaultEvent, ParseStatus

logger = logging.getLogger("ifh.adapters.api_pull")

_CST = timezone(timedelta(hours=8))

#: 单页上限（条）。超过即钳制，防厂商一次回超量。
PAGE_SIZE_MAX = 500

#: 分页死循环防护：最多拉取页数与游标重复检测。
MAX_PAGES = 10_000

#: 超时约定（spec：连接超时 5s、总超时 30s）。
CONNECT_TIMEOUT_S = 5.0
TOTAL_TIMEOUT_S = 30.0

#: 重试约定：429 与 5xx 退避重试 ≤2 次。
MAX_RETRIES = 2
RETRY_BACKOFF_BASE_S = 0.5

#: 厂商回执码 → 稳定可观测码。命中即映射；未命中的保留原码标 vendor_unknown。
RECEIPT_CODE_MAP: Dict[str, str] = {
    "0": "SUCCESS",
    "SUCCESS": "SUCCESS",
    "OK": "SUCCESS",
    "AUTH_FAILED": "AUTH_INVALID_CREDENTIAL",
    "INVALID_TOKEN": "AUTH_INVALID_CREDENTIAL",
    "401": "AUTH_INVALID_CREDENTIAL",
    "NO_PERMISSION": "AUTH_NO_PRIVILEGE",
    "403": "AUTH_NO_PRIVILEGE",
    "RATE_LIMITED": "RETRYABLE_RATE_LIMIT",
    "THROTTLED": "RETRYABLE_RATE_LIMIT",
    "429": "RETRYABLE_RATE_LIMIT",
    "SERVER_ERROR": "RETRYABLE_SERVER",
    "500": "RETRYABLE_SERVER",
    "502": "RETRYABLE_SERVER",
    "503": "RETRYABLE_SERVER",
    "504": "RETRYABLE_SERVER",
    "PARTIAL_SUCCESS": "PARTIAL_SUCCESS",
}

RETRYABLE_CODES = frozenset(("RETRYABLE_RATE_LIMIT", "RETRYABLE_SERVER"))
HARD_AUTH_CODES = frozenset(("AUTH_INVALID_CREDENTIAL", "AUTH_NO_PRIVILEGE"))

#: 接口条目字段别名（厂商字段名不统一，与文件投递同一套口径）。
ITEM_FIELD_ALIASES: Dict[str, Tuple[str, ...]] = {
    "event_time": ("event_time", "error_time", "log_time", "occurred_at", "时间"),
    "interface_code": ("interface_code", "interface", "接口编码", "接口码"),
    "caller_system": ("caller_system", "caller", "调用方"),
    "raw_error_code": ("error_code", "raw_error_code", "err_code", "错误码"),
    "error_text": ("error_text", "error_msg", "message", "错误描述", "错误信息"),
    "payload": ("payload", "request_body", "body", "报文"),
    "item_status": ("status", "item_status", "处理状态"),
    "item_error_code": ("item_error_code", "item_error", "行错误码"),
}


@dataclass
class PageReceipt:
    """一页回执的解析结果。"""

    stable_code: str
    raw_code: str
    message: str = ""
    request_id: str = ""
    items: List[Dict[str, Any]] = field(default_factory=list)
    next_cursor: str = ""
    has_more: bool = False
    vendor_unknown: bool = False


def _pick(item: Dict[str, Any], canonical: str) -> str:
    for alias in ITEM_FIELD_ALIASES[canonical]:
        if alias in item and item[alias] is not None:
            return str(item[alias]).strip()
    return ""


def parse_receipt(payload: Any) -> PageReceipt:
    """解析回执信封；结构不认识时按 vendor_unknown 保留原样，不猜语义。"""
    if not isinstance(payload, dict):
        return PageReceipt(stable_code="VENDOR_UNKNOWN", raw_code=str(type(payload)), vendor_unknown=True)
    receipt = payload.get("receipt") or payload.get("result") or {}
    data = payload.get("data") or {}
    raw_code = str(receipt.get("code", "")) if isinstance(receipt, dict) else str(receipt)
    stable = RECEIPT_CODE_MAP.get(raw_code) or RECEIPT_CODE_MAP.get(raw_code.upper())
    vendor_unknown = stable is None
    if stable is None:
        stable = "VENDOR_UNKNOWN"
    items = data.get("items") if isinstance(data, dict) else None
    return PageReceipt(
        stable_code=stable,
        raw_code=raw_code,
        message=str(receipt.get("message", "")) if isinstance(receipt, dict) else "",
        request_id=str(receipt.get("request_id", "")) if isinstance(receipt, dict) else "",
        items=list(items) if isinstance(items, list) else [],
        next_cursor=str(data.get("next_cursor", "")) if isinstance(data, dict) else "",
        has_more=bool(data.get("has_more", False)) if isinstance(data, dict) else False,
        vendor_unknown=vendor_unknown,
    )


class ApiPullAdapter(SourceAdapter):
    """正式接口 / 前置机分页拉取 adapter。"""

    source_kind = "api_pull"

    def __init__(
        self,
        *,
        endpoint: str,
        session: Optional[Any] = None,
        idempotency_key: str = "",
        page_size: int = 100,
        max_retries: int = MAX_RETRIES,
        connect_timeout: float = CONNECT_TIMEOUT_S,
        total_timeout: float = TOTAL_TIMEOUT_S,
        ingest_time: Optional[str] = None,
        sleep: Callable[[float], None] = time.sleep,
        method: str = "GET",
    ) -> None:
        if not endpoint:
            raise AdapterError("CONFIG_MISSING", "接口端点未配置（endpoint 为空）")
        self.endpoint = endpoint
        self.method = method.upper()
        self.idempotency_key = idempotency_key
        self.page_size = min(max(page_size, 1), PAGE_SIZE_MAX)
        self.max_retries = max_retries
        self.connect_timeout = connect_timeout
        self.total_timeout = total_timeout
        self.ingest_time = ingest_time
        self._sleep = sleep
        self._session = session
        #: 幂等重投去重：同键下已入库的 (payload_digest, event_time)。
        self._seen: Set[Tuple[str, str]] = set()
        self.duplicate_count = 0

    # -- HTTP 会话 ---------------------------------------------------------

    def _http_session(self) -> Any:
        if self._session is not None:
            return self._session
        try:
            import requests  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover
            raise AdapterError(
                "DEPENDENCY_MISSING", f"正式接口拉取需要 requests：{exc}",
            ) from exc
        self._session = requests.Session()
        return self._session

    def _request_once(self, params: Dict[str, Any], deadline: float) -> PageReceipt:
        """发一页请求；HTTP 层异常映射为稳定错误码（429/5xx 可重试）。"""
        session = self._http_session()
        headers: Dict[str, str] = {"Accept": "application/json"}
        if self.idempotency_key:
            # 重投必须带原幂等键：重试之间键不变。
            headers["Idempotency-Key"] = self.idempotency_key
        timeout = (self.connect_timeout, max(0.1, min(self.total_timeout, deadline - time.monotonic())))
        try:
            response = session.request(
                self.method, self.endpoint, params=params, headers=headers, timeout=timeout,
            )
        except Exception as exc:  # requests 异常族 / 超时
            text = str(exc).lower()
            if "timeout" in text or "timed out" in text:
                raise AdapterError("API_TIMEOUT", f"接口请求超时：{exc}") from exc
            raise AdapterError("API_UNREACHABLE", f"接口不可达：{exc}") from exc

        status = getattr(response, "status_code", 200)
        if status in (429, 500, 502, 503, 504):
            raise AdapterError(
                "RETRYABLE_RATE_LIMIT" if status == 429 else "RETRYABLE_SERVER",
                f"接口返回可重试状态码 {status}",
            )
        if status in (401, 403):
            raise AdapterError(
                "AUTH_INVALID_CREDENTIAL" if status == 401 else "AUTH_NO_PRIVILEGE",
                f"接口鉴权失败 {status}：报「凭据无效」而非「无历史」",
            )
        if status >= 400:
            raise AdapterError("API_HTTP_ERROR", f"接口返回 HTTP {status}")

        try:
            payload = response.json()
        except Exception as exc:
            raise AdapterError("RECEIPT_UNPARSEABLE", f"回执不是合法 JSON：{exc}") from exc
        return parse_receipt(payload)

    def _request_page(self, params: Dict[str, Any], deadline: float) -> PageReceipt:
        """带退避重试的单页请求：429 / 5xx / 超时重试 ≤2 次，重投带原幂等键。"""
        attempts = 0
        while True:
            try:
                return self._request_once(params, deadline)
            except AdapterError as exc:
                retryable = exc.error_code in RETRYABLE_CODES or exc.error_code == "API_TIMEOUT"
                if not retryable or attempts >= self.max_retries:
                    raise
                attempts += 1
                delay = RETRY_BACKOFF_BASE_S * (2 ** (attempts - 1))
                logger.warning(
                    "接口页请求失败（%s），第 %d/%d 次重试，幂等键=%s",
                    exc.error_code, attempts, self.max_retries, self.idempotency_key or "（无）",
                )
                self._sleep(delay)
                if time.monotonic() > deadline:
                    raise AdapterError("API_TOTAL_TIMEOUT", "总超时 30s 耗尽，停止重试") from exc

    # -- 契约实现 ---------------------------------------------------------

    def collect_detail(self) -> CollectResult:
        ingest_ts = self.ingest_time or datetime.now(_CST).isoformat()
        deadline = time.monotonic() + self.total_timeout
        result = CollectResult(source_ref=self.endpoint, source_kind=self.source_kind)
        result.extra["idempotency_key"] = self.idempotency_key

        cursor: Optional[str] = None
        page_no = 0
        seen_cursors: Set[str] = set()
        item_offset = 0  # 跨页累计：source_line 用流内全局序号，页内序号会有歧义
        while True:
            page_no += 1
            if page_no > MAX_PAGES:
                result.failures.append(
                    failure_for("PAGE_LIMIT_EXCEEDED", f"拉取页数超过上限 {MAX_PAGES}，防死循环截断",
                                self.endpoint, 0)
                )
                break
            params: Dict[str, Any] = {"page": page_no, "page_size": self.page_size}
            if cursor:
                params["cursor"] = cursor
            try:
                receipt = self._request_page(params, deadline)
            except AdapterError as exc:
                if exc.error_code in RETRYABLE_CODES or exc.error_code in ("API_TIMEOUT", "API_TOTAL_TIMEOUT", "API_UNREACHABLE"):
                    # 瞬时故障重试耗尽：降级为「采集中断」，不报「无历史」（R8）
                    result.failures.append(
                        failure_for(exc.error_code, exc.message, self.endpoint, page_no)
                    )
                    result.extra["collect_state"] = "采集中断"
                    break
                raise

            if receipt.vendor_unknown:
                # 未知回执码：保留原码标 vendor_unknown，不猜语义；有数据照处理。
                result.failures.append(
                    failure_for(
                        "VENDOR_UNKNOWN",
                        f"未知回执码 {receipt.raw_code!r}，保留原码不猜语义",
                        self.endpoint, page_no,
                    )
                )
            if receipt.stable_code in HARD_AUTH_CODES:
                raise AdapterError(receipt.stable_code, receipt.message or "接口鉴权失败")
            if receipt.stable_code in RETRYABLE_CODES:
                # 回执层可重试码：_request_page 已重试过仍失败 → 中断降级
                result.failures.append(
                    failure_for(receipt.stable_code, receipt.message or "回执可重试码耗尽",
                                self.endpoint, page_no)
                )
                result.extra["collect_state"] = "采集中断"
                break

            self._absorb_items(result, receipt, ingest_ts, start_offset=item_offset)
            item_offset += len(receipt.items)

            if not receipt.has_more and not receipt.next_cursor:
                break
            if receipt.next_cursor and receipt.next_cursor in seen_cursors:
                result.failures.append(
                    failure_for("PAGE_CURSOR_LOOP", f"游标重复（{receipt.next_cursor!r}），防死循环停止",
                                self.endpoint, page_no)
                )
                break
            if receipt.next_cursor:
                seen_cursors.add(receipt.next_cursor)
            cursor = receipt.next_cursor or None

        result.extra.setdefault("collect_state", "已采到")
        result.extra["pages"] = page_no
        return result

    def _absorb_items(
        self,
        result: CollectResult,
        receipt: PageReceipt,
        ingest_ts: str,
        *,
        start_offset: int = 0,
    ) -> None:
        """把一页条目拆成事件与失败：部分成功时两边计数都进摘要。"""
        for offset, item in enumerate(receipt.items, start=1):
            line_no = start_offset + offset
            if not isinstance(item, dict):
                result.failures.append(
                    failure_for("ITEM_MALFORMED", f"第 {offset} 条不是对象，不可解析",
                                self.endpoint, line_no)
                )
                result.total_rows += 1
                continue
            result.total_rows += 1

            item_status = _pick(item, "item_status").lower()
            item_error = _pick(item, "item_error_code")
            if item_status in ("failed", "fail", "error") or (item_status and item_status != "success"):
                code = RECEIPT_CODE_MAP.get(item_error.upper(), "VENDOR_UNKNOWN") if item_error else "ITEM_FAILED"
                result.failures.append(
                    failure_for(
                        code,
                        f"条目失败：{item_error or item_status or '未给错误码'}"
                        + ("（vendor_unknown，保留原码）" if code == "VENDOR_UNKNOWN" and item_error else ""),
                        self.endpoint,
                        line_no,
                        preview=str(item.get("error_text") or item.get("message") or "")[:120],
                    )
                )
                continue

            event = self._item_to_event(item, ingest_ts, source_line=line_no)
            if event is None:
                result.failures.append(
                    failure_for("ROW_REQUIRED_EMPTY", "条目缺接口编码或错误文案，不静默补默认值",
                                self.endpoint, line_no)
                )
                continue

            dedup_key = (event.payload_digest, event.event_time)
            if self.idempotency_key and dedup_key in self._seen:
                # 幂等重投：同键同事实不产生第二份
                self.duplicate_count += 1
                result.duplicate_rows += 1
                continue
            self._seen.add(dedup_key)
            result.events.append(event)

    def _item_to_event(self, item: Dict[str, Any], ingest_ts: str, *, source_line: int) -> Optional[FaultEvent]:
        interface_code = _pick(item, "interface_code")
        error_text = _pick(item, "error_text")
        if not interface_code or not error_text:
            return None
        raw_error_code = _pick(item, "raw_error_code")
        normalized = normalize_error_code(raw_error_code, error_text)
        payload = _pick(item, "payload")
        digest = payload_digest(payload)
        if digest:
            shape = payload_shape(payload)
        else:
            digest = degraded_digest(interface_code, raw_error_code, error_text)
            shape = ""
        event_time = _parse_time(_pick(item, "event_time"), ingest_ts)
        return FaultEvent(
            event_time=event_time,
            ingest_time=ingest_ts,
            interface_code=interface_code,
            caller_system=_pick(item, "caller_system"),
            raw_error_code=raw_error_code,
            normalized_error_code=normalized.normalized_error_code,
            error_text=error_text,
            payload_digest=digest,
            payload_shape=shape,
            source_ref=self.endpoint,
            source_line=source_line,
            batch_date=event_time[:10],
            source_kind="api_pull",
            parse_status=ParseStatus.OK.value,
            normalize_status=normalized.status,
        )

    def describe(self) -> Dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "endpoint_configured": bool(self.endpoint),
            "page_size": self.page_size,
            "idempotency_key": self.idempotency_key or "（无）",
        }
