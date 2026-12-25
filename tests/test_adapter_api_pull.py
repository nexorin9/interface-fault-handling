"""任务 18：正式接口与前置机 adapter 测试。

HTTP 会话用替身注入（仅测试数据层，不是最终对接方式）；
生产路径走 requests + 真实端点配置。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from ifh.adapters.api_pull import (
    PAGE_SIZE_MAX,
    ApiPullAdapter,
    parse_receipt,
)
from ifh.adapters.base import AdapterError, SourceAdapter


def _item(i: int, *, status: str = "success", error_code: str = "") -> Dict[str, Any]:
    item = {
        "event_time": f"2026-12-06T{8 + i % 12:02d}:{(i * 7) % 60:02d}:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT" if i % 2 == 0 else "LIS-REPORT-QUERY",
        "caller_system": "HIS",
        "error_code": "ORA-12154" if i % 3 == 0 else "",
        "error_text": f"接口调用失败样例 {i}：数据库连接超时或报文校验未过",
        "payload": f'{{"seq":{i}}}',
    }
    if status != "success":
        item["status"] = status
    if error_code:
        item["item_error_code"] = error_code
    return item


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        return self._payload


class FakeSession:
    """按调用次序返回预置回执；记录每次请求的参数与头。"""

    def __init__(self, responses: List[Any]) -> None:
        self.responses = list(responses)
        self.requests: List[Dict[str, Any]] = []

    def request(self, method: str, url: str, *, params: Optional[dict] = None,
                headers: Optional[dict] = None, timeout: Any = None) -> FakeResponse:
        self.requests.append({"method": method, "url": url, "params": params,
                              "headers": headers or {}, "timeout": timeout})
        if not self.responses:
            raise AssertionError("FakeSession 回执用尽：可能死循环")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        if isinstance(nxt, tuple):  # (payload, status_code)
            return FakeResponse(nxt[0], nxt[1])
        return FakeResponse(nxt)


def _pages(items_per_page: int, pages: int, *, start: int = 0) -> List[Dict[str, Any]]:
    """构造多页回执序列：has_more + next_cursor 驱动翻页。"""
    out = []
    for p in range(pages):
        items = [_item(start + p * items_per_page + i) for i in range(items_per_page)]
        out.append({
            "receipt": {"code": "0", "message": "success", "request_id": f"req-{p}"},
            "data": {
                "items": items,
                "next_cursor": f"cursor-{p + 1}" if p < pages - 1 else "",
                "has_more": p < pages - 1,
            },
        })
    return out


def test_pagination_three_pages_twelve_items():
    """分页 3 页共 12 条：cursor 透传、has_more 驱动、页数计数正确。"""
    session = FakeSession(_pages(4, 3))
    adapter = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session)
    assert isinstance(adapter, SourceAdapter)
    result = adapter.collect_detail()
    assert len(result.events) == 12
    assert result.extra["pages"] == 3
    assert result.extra["collect_state"] == "已采到"
    # 第 2、3 页带上一页回执的 cursor
    assert session.requests[1]["params"]["cursor"] == "cursor-1"
    assert session.requests[2]["params"]["cursor"] == "cursor-2"
    for event in result.events:
        assert event.source_ref == "https://esb.internal/api/errors"
        assert event.source_line >= 1
        assert event.payload_digest


def test_receipt_error_code_maps_to_stable_code():
    """回执错误码：AUTH_FAILED → AUTH_INVALID_CREDENTIAL（报凭据无效，不报无历史）。"""
    session = FakeSession([{
        "receipt": {"code": "AUTH_FAILED", "message": "token invalid"},
        "data": {"items": []},
    }])
    adapter = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session)
    with pytest.raises(AdapterError) as exc_info:
        adapter.collect_detail()
    assert exc_info.value.error_code == "AUTH_INVALID_CREDENTIAL"


def test_unknown_receipt_code_kept_as_vendor_unknown():
    """未知回执码：保留原码并标 vendor_unknown，不猜语义；数据照处理。"""
    page = {
        "receipt": {"code": "XYZ-99", "message": "厂商私有码"},
        "data": {"items": [_item(0)], "has_more": False},
    }
    session = FakeSession([page])
    adapter = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session)
    result = adapter.collect_detail()
    assert len(result.events) == 1
    assert result.failure_count == 1
    failure = result.failures[0]
    assert failure.error_code == "VENDOR_UNKNOWN"
    assert "XYZ-99" in failure.message


def test_partial_success_both_counts_in_summary():
    """部分成功：2 条失败进失败清单、成功条目进事实层，两个计数都出现在摘要。"""
    page = {
        "receipt": {"code": "PARTIAL_SUCCESS", "message": "部分成功"},
        "data": {
            "items": [
                _item(0),
                _item(1, status="failed", error_code="PAYLOAD_REJECTED"),
                _item(2),
                _item(3, status="failed", error_code="XYZ-77"),
            ],
            "has_more": False,
        },
    }
    session = FakeSession([page])
    adapter = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session)
    result = adapter.collect_detail()
    summary = result.summary()
    assert summary["collected"] == 2
    assert summary["failures"] == 2
    # 两个行错误码都未收录：保留原码标 vendor_unknown，不猜语义
    assert [f.error_code for f in result.failures] == ["VENDOR_UNKNOWN", "VENDOR_UNKNOWN"]
    assert "PAYLOAD_REJECTED" in result.failures[0].message
    assert "XYZ-77" in result.failures[1].message


def test_idempotent_replay_no_duplicate_events():
    """幂等重投：同键重放同一回执不产生第二份事件，重复条数进摘要。"""
    session = FakeSession(_pages(4, 2) + _pages(4, 2))
    adapter = ApiPullAdapter(
        endpoint="https://esb.internal/api/errors", session=session, idempotency_key="pull-20261206-01",
    )
    first = adapter.collect_detail()
    assert len(first.events) == 8
    second = adapter.collect_detail()
    assert len(second.events) == 0, "重投不应产生新事件"
    assert second.duplicate_rows == 8
    assert adapter.duplicate_count == 8
    # 重投带原幂等键：每次请求头都有同一个 Idempotency-Key
    keys = {r["headers"].get("Idempotency-Key") for r in session.requests}
    assert keys == {"pull-20261206-01"}


def test_retry_on_429_and_5xx_with_backoff_limited():
    """429 / 5xx 退避重试 ≤2 次：两次失败后第三次成功；重试间幂等键不变。"""
    sleeps: List[float] = []
    session = FakeSession([
        ({}, 429),
        ({}, 503),
        _pages(2, 1)[0],
    ])
    adapter = ApiPullAdapter(
        endpoint="https://esb.internal/api/errors", session=session,
        idempotency_key="pull-retry", sleep=sleeps.append,
    )
    result = adapter.collect_detail()
    assert len(result.events) == 2
    assert len(sleeps) == 2, "应恰好退避两次"
    assert sleeps[1] > sleeps[0], "退避应指数增长"
    keys = [r["headers"].get("Idempotency-Key") for r in session.requests]
    assert keys == ["pull-retry", "pull-retry", "pull-retry"], "重投必须带原幂等键"


def test_retry_exhausted_degrades_to_interrupted():
    """重试耗尽（始终 429）：降级为「采集中断」，不报「无历史」。"""
    session = FakeSession([({}, 429)] * 5)
    adapter = ApiPullAdapter(
        endpoint="https://esb.internal/api/errors", session=session, sleep=lambda _s: None,
    )
    result = adapter.collect_detail()
    assert result.extra["collect_state"] == "采集中断"
    assert result.failures[0].error_code in ("RETRYABLE_RATE_LIMIT", "RETRYABLE_SERVER")


def test_page_size_clamped_to_max():
    """单页上限 500：page_size 超过即钳制。"""
    session = FakeSession(_pages(1, 1))
    adapter = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session, page_size=1000)
    assert adapter.page_size == PAGE_SIZE_MAX
    adapter.collect_detail()
    assert session.requests[0]["params"]["page_size"] == PAGE_SIZE_MAX


def test_cursor_loop_guard_stops():
    """游标重复：防死循环，停止并落 PAGE_CURSOR_LOOP。"""
    stuck = {
        "receipt": {"code": "0"},
        "data": {"items": [_item(0)], "next_cursor": "same-cursor", "has_more": True},
    }
    session = FakeSession([stuck, dict(stuck)])
    adapter = ApiPullAdapter(endpoint="https://esb.internal/api/errors", session=session)
    result = adapter.collect_detail()
    assert any(f.error_code == "PAGE_CURSOR_LOOP" for f in result.failures)
    assert result.extra["pages"] <= 3


def test_parse_receipt_handles_unknown_structure():
    """回执结构不认识：vendor_unknown 兜底，不抛错不猜语义。"""
    receipt = parse_receipt({"something_else": 1})
    assert receipt.vendor_unknown is True
    assert receipt.stable_code == "VENDOR_UNKNOWN"
    assert parse_receipt("not-a-dict").vendor_unknown is True


def test_missing_endpoint_raises_config_error():
    """端点未配置：启动即报错，不静默跳过。"""
    with pytest.raises(AdapterError) as exc_info:
        ApiPullAdapter(endpoint="")
    assert exc_info.value.error_code == "CONFIG_MISSING"