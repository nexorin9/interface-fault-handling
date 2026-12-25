"""任务 46：ITSM REST 真实出站客户端协议兼容性测试。

本地 HTTP 替身（仅测试数据层，不是最终对接方式）断言：请求头（Bearer +
Idempotency-Key）、请求体 11 字段、响应解析、凭据位缺失启动报错、错误码映射、
响应不落患者可识别明细。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest

from ifh.writeback.itsm_client import (
    ENV_BASE_URL,
    ENV_TOKEN,
    ERR_409_IN_FLIGHT,
    ERR_422_FINGERPRINT,
    ERR_CREDENTIAL_INVALID,
    ERR_CLIENT_ERROR,
    ERR_PROTOCOL_ERROR,
    ERR_RATE_LIMITED,
    ERR_SERVER_ERROR,
    ERR_TIMEOUT,
    ERR_UNREACHABLE,
    INCIDENTS_PATH,
    ItsmClientError,
    ItsmConfigError,
    ItsmRestClient,
    RETRYABLE_ERROR_CODES,
)
from ifh.writeback.mainpath import ITSM_BODY_FIELDS


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        return self._payload


class FakeSession:
    """本地 HTTP 替身：记录请求并返回预置响应。"""

    def __init__(self, responses: List[Any]) -> None:
        self.responses = list(responses)
        self.requests: List[Dict[str, Any]] = []

    def post(self, url: str, *, json: Any = None, headers: Optional[dict] = None,
             timeout: Any = None) -> FakeResponse:
        self.requests.append({"url": url, "body": json, "headers": headers or {}, "timeout": timeout})
        if not self.responses:
            raise AssertionError("FakeSession 响应耗尽")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        if isinstance(nxt, tuple):
            return FakeResponse(nxt[0], nxt[1])
        return nxt


def _client(session: FakeSession, **kwargs) -> ItsmRestClient:
    defaults = dict(base_url="https://itsm.internal", token="EXAMPLE-TOKEN", timeout_s=30.0)
    defaults.update(kwargs)
    return ItsmRestClient(session=session, **defaults)


BODY_11 = {
    "title": "HIS-ORDER-SUBMIT CONN_TIMEOUT",
    "interface_code": "HIS-ORDER-SUBMIT",
    "normalized_error_code": "CONN_TIMEOUT",
    "payload_digest": "c84a17dd8006be99",
    "first_seen_at": "2026-12-28T08:00:00+08:00",
    "last_seen_at": "2026-12-29T08:00:00+08:00",
    "recurrence_count": 2,
    "prior_handling": [{"fact_id": "f1", "source_ref": "TK-EXAMPLE-1", "source_line": 3,
                        "handled_by": "E2", "occurred_at": "2026-11-01T08:00:00+08:00"}],
    "evidence_refs": [{"source_ref": "drop.csv", "source_line": 2}],
    "resolution_draft": "补白名单后解决",
    "submitted_by": "E1001",
}


def test_request_protocol_headers_and_url():
    """请求协议：POST {base}/api/v1/incidents + Bearer + Idempotency-Key 头。"""
    session = FakeSession([FakeResponse({"receipt_id": "ITSM-EXAMPLE-1"}, 201)])
    client = _client(session)
    result = client.create_incident(BODY_11, "idem-key-0001")

    request = session.requests[0]
    assert request["url"] == f"https://itsm.internal{INCIDENTS_PATH}"
    assert request["headers"]["Authorization"] == "Bearer EXAMPLE-TOKEN"
    assert request["headers"]["Idempotency-Key"] == "idem-key-0001"
    assert request["headers"]["Content-Type"] == "application/json"
    assert request["timeout"] == (5.0, 30.0)
    assert result["receipt_id"] == "ITSM-EXAMPLE-1"
    assert result["status_code"] == 201


def test_request_body_carries_eleven_fields_unchanged():
    """请求体 11 字段原样透传（客户端不增删不改字段）。"""
    session = FakeSession([FakeResponse({"receipt_id": "ITSM-EXAMPLE-2"}, 200)])
    client = _client(session)
    client.create_incident(BODY_11, "idem-key-0002")
    assert set(session.requests[0]["body"]) == set(ITSM_BODY_FIELDS)
    assert session.requests[0]["body"]["recurrence_count"] == 2
    assert session.requests[0]["body"]["prior_handling"][0]["source_line"] == 3


def test_receipt_id_parsing_two_shapes():
    """回执号解析：顶层 receipt_id 与 data.receipt_id 两种形态都认。"""
    session = FakeSession([
        FakeResponse({"receipt_id": "ITSM-TOP"}, 201),
        FakeResponse({"data": {"receipt_id": "ITSM-NESTED"}, "message": "ok"}, 200),
        FakeResponse({"message": "受理中"}, 202),  # 无回执号
    ])
    client = _client(session)
    assert client.create_incident(BODY_11, "k1")["receipt_id"] == "ITSM-TOP"
    assert client.create_incident(BODY_11, "k2")["receipt_id"] == "ITSM-NESTED"
    no_receipt = client.create_incident(BODY_11, "k3")
    assert no_receipt["receipt_id"] == ""
    assert no_receipt["error_code"] == "ITSM_NO_RECEIPT"


def test_missing_credentials_raise_at_startup(monkeypatch):
    """凭据只从环境变量读：缺 ITSM_BASE_URL / ITSM_TOKEN 启动即报错带指引。"""
    monkeypatch.delenv(ENV_BASE_URL, raising=False)
    monkeypatch.delenv(ENV_TOKEN, raising=False)
    with pytest.raises(ItsmConfigError) as exc_info:
        ItsmRestClient()
    message = str(exc_info.value)
    assert ENV_BASE_URL in message and ENV_TOKEN in message
    assert "环境变量" in message


def test_credentials_read_from_env(monkeypatch):
    """配置面：环境变量提供 base_url/token/timeout。"""
    monkeypatch.setenv(ENV_BASE_URL, "https://itsm.internal/")
    monkeypatch.setenv(ENV_TOKEN, "ENV-TOKEN")
    monkeypatch.setenv("ITSM_TIMEOUT_S", "45")
    session = FakeSession([FakeResponse({"receipt_id": "ITSM-ENV"}, 201)])
    client = ItsmRestClient(session=session)
    assert client.timeout_s == 45.0
    result = client.create_incident(BODY_11, "k-env")
    assert session.requests[0]["url"] == f"https://itsm.internal{INCIDENTS_PATH}"
    assert session.requests[0]["headers"]["Authorization"] == "Bearer ENV-TOKEN"
    assert result["receipt_id"] == "ITSM-ENV"


def test_error_code_mapping():
    """错误码映射：409/422/401/429/5xx/其余 4xx 各有稳定码。"""
    cases = [
        (409, ERR_409_IN_FLIGHT),
        (422, ERR_422_FINGERPRINT),
        (401, ERR_CREDENTIAL_INVALID),
        (403, ERR_CREDENTIAL_INVALID),
        (429, ERR_RATE_LIMITED),
        (500, ERR_SERVER_ERROR),
        (503, ERR_SERVER_ERROR),
        (400, ERR_CLIENT_ERROR),
        (418, ERR_CLIENT_ERROR),
    ]
    for status, expected_code in cases:
        session = FakeSession([FakeResponse({"message": "err"}, status)])
        client = _client(session)
        with pytest.raises(ItsmClientError) as exc_info:
            client.create_incident(BODY_11, "k-err")
        assert exc_info.value.error_code == expected_code, status
        assert exc_info.value.status_code == status


def test_credential_invalid_not_reported_as_no_history():
    """401 报「凭据无效」而非「无历史」（R8 口径）。"""
    session = FakeSession([FakeResponse({"message": "token expired"}, 401)])
    client = _client(session)
    with pytest.raises(ItsmClientError) as exc_info:
        client.create_incident(BODY_11, "k-auth")
    assert "凭据无效" in exc_info.value.message
    assert "无历史" not in exc_info.value.message


def test_timeout_and_unreachable():
    """超时与不可达：稳定码 + 可重试集合包含它们。"""
    session = FakeSession([TimeoutError("connection timed out")])
    client = _client(session)
    with pytest.raises(ItsmClientError) as exc_info:
        client.create_incident(BODY_11, "k-timeout")
    assert exc_info.value.error_code == ERR_TIMEOUT

    session2 = FakeSession([ConnectionError("connection refused")])
    client2 = _client(session2)
    with pytest.raises(ItsmClientError) as exc_info:
        client2.create_incident(BODY_11, "k-unreachable")
    assert exc_info.value.error_code == ERR_UNREACHABLE

    assert ERR_TIMEOUT in RETRYABLE_ERROR_CODES
    assert ERR_RATE_LIMITED in RETRYABLE_ERROR_CODES
    assert ERR_SERVER_ERROR in RETRYABLE_ERROR_CODES


def test_protocol_error_on_malformed_response():
    """响应非 JSON / 结构错误 → ITSM_PROTOCOL_ERROR，不崩溃。"""
    class BadJsonResponse:
        status_code = 200

        def json(self):
            raise ValueError("not json")

    session = FakeSession([BadJsonResponse()])
    client = _client(session)
    with pytest.raises(ItsmClientError) as exc_info:
        client.create_incident(BODY_11, "k-bad")
    assert exc_info.value.error_code == ERR_PROTOCOL_ERROR

    session2 = FakeSession([FakeResponse(["not", "a", "dict"], 200)])
    client2 = _client(session2)
    with pytest.raises(ItsmClientError):
        client2.create_incident(BODY_11, "k-list")


def test_response_message_redacted():
    """响应体不落患者可识别明细：message 过脱敏后才进返回值。"""
    session = FakeSession([FakeResponse(
        {"message": "工单关联患者 13812345678 已登记", "receipt_id": "ITSM-RED"}, 201,
    )])
    client = _client(session)
    result = client.create_incident(BODY_11, "k-redact")
    assert "13812345678" not in result["message"]
    assert "[手机号已脱敏]" in result["message"]
    assert result["receipt_id"] == "ITSM-RED"


def test_missing_idempotency_key_rejected():
    """写回必须带幂等键：空键启动即拒（重投须带原幂等键）。"""
    session = FakeSession([FakeResponse({"receipt_id": "X"}, 201)])
    client = _client(session)
    with pytest.raises(ItsmClientError) as exc_info:
        client.create_incident(BODY_11, "")
    assert exc_info.value.error_code == ERR_PROTOCOL_ERROR
    assert session.requests == []  # 未发出请求


def test_describe_reports_configuration_presence_only():
    """自检信息只报「是否配置」，不报凭据值。"""
    client = _client(FakeSession([]))
    info = client.describe()
    assert info["base_url_configured"] is True
    assert info["token_configured"] is True
    assert "EXAMPLE-TOKEN" not in json.dumps(info, ensure_ascii=False)