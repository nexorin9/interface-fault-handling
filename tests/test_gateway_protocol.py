"""任务 8：ModelGateway 协议兼容性测试。

本地 OpenAI-compatible 替身（仅测试数据层，不是最终对接方式）验证：
请求体结构、JSON Schema 强约束、超时、401 立即停、重试计数、降级与审计元数据。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest

from ifh.gateway.model import (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_MODEL_NAME,
    FACTS_SCHEMA,
    GatewayConfig,
    GatewayConfigError,
    ModelGateway,
    ModelGatewayError,
)

VALID_FACTS = {
    "facts": [
        {
            "interface_code": "HIS-ORDER-SUBMIT",
            "normalized_error_code": "CONN_TIMEOUT",
            "root_cause": "中间件与 HIS 库之间网络白名单缺失",
            "summary": "订单提交接口数据库连接超时，疑似网络链路问题",
            "evidence_span": {"start": 0, "end": 18},
            "confidence": 0.86,
        },
    ],
}


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        return self._payload


class FakeSession:
    """按预置次序返回响应/异常；记录每次请求的 body 与头。"""

    def __init__(self, responses: List[Any]) -> None:
        self.responses = list(responses)
        self.requests: List[Dict[str, Any]] = []

    def post(self, url: str, *, data: Any = None, headers: Optional[dict] = None,
             timeout: Any = None) -> FakeResponse:
        self.requests.append({"url": url, "body": json.loads(data.decode("utf-8")),
                              "headers": headers or {}, "timeout": timeout})
        if not self.responses:
            raise AssertionError("FakeSession 响应耗尽：可能死循环")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        if isinstance(nxt, tuple):
            return FakeResponse(nxt[0], nxt[1])
        return nxt


def _chat_response(content: str, request_id: str = "chatcmpl-EXAMPLE-1") -> FakeResponse:
    return FakeResponse({
        "id": request_id,
        "choices": [{"message": {"role": "assistant", "content": content}}],
    })


def _gateway(session: FakeSession, sleeps: Optional[List[float]] = None) -> ModelGateway:
    config = GatewayConfig(base_url="https://maas.internal/v1", api_key="EXAMPLE-KEY",
                           model="hospital-extract-7b", max_retries=2)
    return ModelGateway(
        config, session=session,
        sleep=(sleeps.append if sleeps is not None else lambda _s: None),
    )


EVENTS = [
    {
        "event_time": "2026-12-09T08:00:01+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "caller_system": "HIS",
        "raw_error_code": "ORA-12154",
        "error_text": "调用订单提交接口时数据库连接超时，联系人手机 13812345678",
        "payload_shape": "order_type,dept_code",
    },
]


def test_request_body_follows_openai_compatible_protocol():
    """请求体结构：POST /chat/completions、Bearer 头、response_format JSON Schema、temperature 0。"""
    session = FakeSession([_chat_response(json.dumps(VALID_FACTS, ensure_ascii=False))])
    result = _gateway(session).extract_facts(EVENTS, batch_ref="batch-1")
    assert result.ok and not result.degraded
    req = session.requests[0]
    assert req["url"] == "https://maas.internal/v1/chat/completions"
    assert req["headers"]["Authorization"] == "Bearer EXAMPLE-KEY"
    body = req["body"]
    assert body["model"] == "hospital-extract-7b"
    assert body["temperature"] == 0
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == FACTS_SCHEMA
    assert body["messages"][0]["role"] == "system"
    # 输入脱敏：手机号不进模型请求
    assert "13812345678" not in json.dumps(body, ensure_ascii=False)
    assert "[手机号已脱敏]" in json.dumps(body, ensure_ascii=False)
    # 超时参数：连接 5s / 总 30s
    assert req["timeout"] == (5.0, 30.0)


def test_valid_response_parsed_to_facts():
    """合法响应：facts 通过 schema 校验进入结果，置信度在 0-1。"""
    session = FakeSession([_chat_response(json.dumps(VALID_FACTS, ensure_ascii=False))])
    result = _gateway(session).extract_facts(EVENTS)
    assert result.ok
    assert len(result.facts) == 1
    fact = result.facts[0]
    assert fact["interface_code"] == "HIS-ORDER-SUBMIT"
    assert 0 <= fact["confidence"] <= 1
    assert result.audit is not None and result.audit.schema_valid is True


def test_schema_invalid_retries_once_then_degrades():
    """schema 校验失败重试 1 次（带纠错提示），仍失败降级并落原因。"""
    bad = json.dumps({"facts": [{"interface_code": "X"}]}, ensure_ascii=False)  # 缺必填字段
    session = FakeSession([
        _chat_response(bad),
        _chat_response(bad),  # 纠错后仍不合规
    ])
    result = _gateway(session).extract_facts(EVENTS)
    assert not result.ok and result.degraded
    assert result.error_code == "SCHEMA_INVALID"
    assert len(session.requests) == 2, "应恰好重试 1 次"
    # 第二次请求带上纠错提示
    remediation = session.requests[1]["body"]["messages"][-1]["content"]
    assert "schema" in remediation.lower() or "JSON" in remediation
    assert result.audit is not None and result.audit.degraded is True
    assert result.audit.schema_valid is False


def test_schema_invalid_then_valid_after_remediation():
    """纠错重试后合规则成功（重试不是白重试）。"""
    bad = json.dumps({"facts": "not-an-array"}, ensure_ascii=False)
    session = FakeSession([
        _chat_response(bad),
        _chat_response(json.dumps(VALID_FACTS, ensure_ascii=False)),
    ])
    result = _gateway(session).extract_facts(EVENTS)
    assert result.ok and not result.degraded
    assert len(session.requests) == 2


def test_401_stops_immediately_reports_credential_invalid():
    """401 立即停并报「凭据无效」，不重试、不得报成「无历史」。"""
    session = FakeSession([({}, 401)])
    result = _gateway(session).extract_facts(EVENTS)
    assert not result.ok and result.degraded
    assert result.error_code == "CREDENTIAL_INVALID"
    assert "凭据无效" in result.error_message
    assert len(session.requests) == 1, "401 不得重试"
    assert result.audit is not None and result.audit.error_code == "CREDENTIAL_INVALID"


def test_429_and_5xx_retry_with_backoff_capped():
    """429 / 5xx 指数退避重试 ≤2 次；耗尽后降级。"""
    sleeps: List[float] = []
    session = FakeSession([({}, 429), ({}, 503), ({}, 500)])
    result = _gateway(session, sleeps).extract_facts(EVENTS)
    assert not result.ok and result.degraded
    assert result.error_code in ("MODEL_RATE_LIMITED", "MODEL_SERVER_ERROR")
    assert len(session.requests) == 3, "最多 1+2=3 次请求"
    assert sleeps == [0.5, 1.0], "指数退避"


def test_429_then_success():
    """429 后重试成功：attempts 计数进审计。"""
    session = FakeSession([({}, 429), _chat_response(json.dumps(VALID_FACTS, ensure_ascii=False))])
    result = _gateway(session).extract_facts(EVENTS)
    assert result.ok
    assert result.audit is not None and result.audit.attempts == 2


def test_timeout_degrades_as_unreachable():
    """连接/读取超时：不重试（总超时 30s 预算），直接降级跑确定性匹配。"""
    session = FakeSession([TimeoutError("connection timed out")])
    result = _gateway(session).extract_facts(EVENTS)
    assert not result.ok and result.degraded
    assert result.error_code == "MODEL_TIMEOUT"
    assert len(session.requests) == 1, "超时不重试"
    assert result.audit is not None and result.audit.degraded is True


def test_other_4xx_fails_directly_and_audited():
    """其余 4xx（如 400）直接失败并落操作账，不重试。"""
    session = FakeSession([({}, 400)])
    result = _gateway(session).extract_facts(EVENTS)
    assert not result.ok and result.degraded
    assert result.error_code == "MODEL_CLIENT_ERROR"
    assert len(session.requests) == 1
    assert result.audit is not None


def test_audit_metadata_complete_and_redacted():
    """审计元数据：request_id/model/输入摘要（脱敏）/输出摘要/耗时/是否降级/schema 结果。"""
    audit_records: List[Any] = []
    config = GatewayConfig(base_url="https://maas.internal/v1", api_key="EXAMPLE-KEY",
                           model="hospital-extract-7b")
    session = FakeSession([_chat_response(json.dumps(VALID_FACTS, ensure_ascii=False))])
    gateway = ModelGateway(config, session=session, audit_sink=audit_records.append)
    gateway.extract_facts(EVENTS)
    assert len(audit_records) == 1
    audit = audit_records[0]
    assert audit.request_id and audit.model == "hospital-extract-7b"
    assert audit.input_digest
    assert "13812345678" not in audit.input_summary_redacted  # 脱敏
    assert audit.duration_ms >= 0
    assert audit.degraded is False
    assert audit.schema_valid is True
    assert audit.created_at


def test_config_from_env_with_guidance(monkeypatch):
    """配置位从环境变量读；缺失即报错并给出指引，不静默跳过。"""
    for name in (ENV_BASE_URL, ENV_API_KEY, ENV_MODEL_NAME):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(GatewayConfigError) as exc_info:
        GatewayConfig.from_env()
    assert ENV_BASE_URL in str(exc_info.value)
    assert ENV_API_KEY in str(exc_info.value)

    monkeypatch.setenv(ENV_BASE_URL, "https://maas.internal/v1")
    monkeypatch.setenv(ENV_API_KEY, "EXAMPLE-KEY")
    monkeypatch.setenv(ENV_MODEL_NAME, "hospital-extract-7b")
    monkeypatch.setenv("MODEL_TIMEOUT_S", "45")
    config = GatewayConfig.from_env()
    assert config.timeout_s == 45.0
    assert config.max_retries == 2  # 默认值


def test_protocol_error_on_malformed_response():
    """响应结构不合 OpenAI 约定（缺 choices）：协议错误降级，不崩溃。"""
    session = FakeSession([FakeResponse({"unexpected": 1})])
    result = _gateway(session).extract_facts(EVENTS)
    assert not result.ok and result.degraded
    assert result.error_code == "MODEL_PROTOCOL_ERROR"