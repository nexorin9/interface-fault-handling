"""单一 ModelGateway：OpenAI-compatible 协议、结构化输出、不可达降级与审计元数据。

业务层只依赖这一个 provider 中立的模型网关，**不 import 厂商 SDK**；院内 MaaS
与云服务共用同一配置面（spec.md §7）：

- 配置 ``MODEL_BASE_URL`` / ``MODEL_API_KEY`` / ``MODEL_NAME`` / ``MODEL_TIMEOUT_S``
  （默认 30s）/ ``MODEL_MAX_RETRIES``（默认 2，指数退避）/ ``MODEL_CONNECT_TIMEOUT_S``（默认 5s）；
- 协议：``POST {base_url}/chat/completions``，``Authorization: Bearer $MODEL_API_KEY``，
  ``response_format`` 用 JSON Schema 强约束 ``facts[]``；
- 错误语义：连接超时 5s / 总超时 30s；429 与 5xx 退避重试 ≤2 次；
  **401 立即停并报「凭据无效」**（不得报成「无历史」）；其余 4xx 直接失败并落操作账；
- schema 校验失败重试 1 次（带纠错提示），仍失败则降级并落原因；
- 降级路径：模型不可达 → 只跑确定性匹配、``degraded=True``、写回按钮禁用、
  状态不推进、界面顶部黄条明示（UI 接线在任务 48–52）；
- 审计元数据：``request_id / model / 输入摘要（脱敏后）/ 输出摘要 / 耗时 /
  是否降级 / schema 校验结果`` 落操作账表（表由任务 32 建、任务 13 接线；
  本模块经 ``audit_sink`` 回调解耦，默认落进程内审计环）。
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

from ifh.redaction import redact_text

logger = logging.getLogger("ifh.gateway.model")

_CST = timezone(timedelta(hours=8))

#: 配置位环境变量（凭据只从环境变量读，无硬编码）。
ENV_BASE_URL = "MODEL_BASE_URL"
ENV_API_KEY = "MODEL_API_KEY"
ENV_MODEL_NAME = "MODEL_NAME"
ENV_TIMEOUT_S = "MODEL_TIMEOUT_S"
ENV_MAX_RETRIES = "MODEL_MAX_RETRIES"
ENV_CONNECT_TIMEOUT_S = "MODEL_CONNECT_TIMEOUT_S"

DEFAULT_TIMEOUT_S = 30.0
DEFAULT_CONNECT_TIMEOUT_S = 5.0
DEFAULT_MAX_RETRIES = 2
RETRY_BACKOFF_BASE_S = 0.5

#: 抽取任务的 JSON Schema（强约束 facts[]，必填项与类型写死）。
FACTS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["facts"],
    "additionalProperties": False,
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "interface_code", "normalized_error_code", "root_cause",
                    "summary", "evidence_span", "confidence",
                ],
                "additionalProperties": False,
                "properties": {
                    "interface_code": {"type": "string"},
                    "normalized_error_code": {"type": "string"},
                    "root_cause": {"type": "string"},
                    "summary": {"type": "string"},
                    "evidence_span": {
                        "type": "object",
                        "required": ["start", "end"],
                        "additionalProperties": False,
                        "properties": {
                            "start": {"type": "integer", "minimum": 0},
                            "end": {"type": "integer", "minimum": 0},
                        },
                    },
                    "confidence": {
                        # 类型强约束为数字；0–1 值域由解析层（engine/extract.py）
                        # 收敛截断——越界不整条丢弃，也不替模型编造新值。
                        "type": "number",
                    },
                },
            },
        },
    },
}

#: 系统提示：只抽事实与根因线索，不做诊断/治疗建议，不编造出处。
SYSTEM_PROMPT = (
    "你是医院信息科接口故障处置系统的抽取协办。把输入的错误流水抽成结构化故障事实："
    "只输出 JSON，facts[] 每条含 interface_code / normalized_error_code / root_cause / "
    "summary / evidence_span（在原始错误文案中的字符起止偏移）/ confidence（0-1）。"
    "不编造接口码与出处；文案里找不到的信息置空字符串；不输出诊断或治疗建议。"
)

REMEDIATION_PROMPT = (
    "上一次输出未通过 JSON Schema 校验：{error}。请只输出符合 schema 的 JSON，"
    "不要输出解释、markdown 或多余字段。"
)


class GatewayConfigError(RuntimeError):
    """模型配置位缺失：启动即报错并给出配置指引，不静默跳过。"""


@dataclass(frozen=True)
class GatewayConfig:
    """模型网关配置（全部来自环境变量或显式注入，无硬编码凭据）。"""

    base_url: str
    api_key: str
    model: str
    timeout_s: float = DEFAULT_TIMEOUT_S
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S
    max_retries: int = DEFAULT_MAX_RETRIES

    @classmethod
    def from_env(cls) -> "GatewayConfig":
        base_url = os.environ.get(ENV_BASE_URL, "").strip()
        api_key = os.environ.get(ENV_API_KEY, "").strip()
        model = os.environ.get(ENV_MODEL_NAME, "").strip()
        missing = [
            name for name, value in
            ((ENV_BASE_URL, base_url), (ENV_API_KEY, api_key), (ENV_MODEL_NAME, model))
            if not value
        ]
        if missing:
            raise GatewayConfigError(
                f"缺少模型配置环境变量：{'、'.join(missing)}；"
                f"请配置 {ENV_BASE_URL} / {ENV_API_KEY} / {ENV_MODEL_NAME}"
                "（OpenAI-compatible 端点，院内 MaaS 与云服务共用同一配置面）",
            )
        return cls(
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_s=_env_float(ENV_TIMEOUT_S, DEFAULT_TIMEOUT_S),
            connect_timeout_s=_env_float(ENV_CONNECT_TIMEOUT_S, DEFAULT_CONNECT_TIMEOUT_S),
            max_retries=int(_env_float(ENV_MAX_RETRIES, DEFAULT_MAX_RETRIES)),
        )


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("环境变量 %s=%r 不是数字，使用默认值 %s", name, raw, default)
        return default


@dataclass
class AuditRecord:
    """一次模型调用的审计元数据（落操作账表；不含凭据、不含患者可识别明细）。"""

    request_id: str
    model: str
    input_digest: str
    input_summary_redacted: str
    output_summary_redacted: str
    duration_ms: int
    degraded: bool
    schema_valid: Optional[bool]
    error_code: str = ""
    error_message: str = ""
    attempts: int = 1
    created_at: str = field(default_factory=lambda: datetime.now(_CST).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        data = dict(self.__dict__)
        return data


AuditSink = Callable[[AuditRecord], None]


class _MemoryAuditSink:
    """默认审计环：进程内保存最近 N 条（任务 13/32 接线 SQLite 操作账表）。"""

    def __init__(self, capacity: int = 256) -> None:
        self.records: List[AuditRecord] = []
        self.capacity = capacity

    def __call__(self, record: AuditRecord) -> None:
        self.records.append(record)
        if len(self.records) > self.capacity:
            del self.records[0]


@dataclass
class ModelCallResult:
    """一次抽取调用的结果。

    - ``ok``：模型返回且 schema 校验通过；
    - ``degraded``：本次未能用模型（不可达/凭据无效/schema 反复失败），
      业务层须只跑确定性匹配、**禁用写回、不推进状态**、界面黄条明示；
    - ``facts``：通过校验的结构化事实（degraded 时为空列表）；
    - ``audit``：本次调用的审计元数据。
    """

    ok: bool
    degraded: bool
    facts: List[Dict[str, Any]]
    error_code: str = ""
    error_message: str = ""
    audit: Optional[AuditRecord] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "degraded": self.degraded,
            "fact_count": len(self.facts),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "audit": self.audit.to_dict() if self.audit else None,
        }


class ModelGateway:
    """OpenAI-compatible 模型网关（单一边界，业务层不耦合厂商 SDK）。"""

    def __init__(
        self,
        config: Optional[GatewayConfig] = None,
        *,
        session: Optional[Any] = None,
        audit_sink: Optional[AuditSink] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config or GatewayConfig.from_env()
        self._session = session
        self._audit_sink: AuditSink = audit_sink or _MemoryAuditSink()
        self._sleep = sleep
        self._clock = clock

    # -- HTTP ---------------------------------------------------------------

    def _http_session(self) -> Any:
        if self._session is not None:
            return self._session
        try:
            import requests  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover
            raise GatewayConfigError(f"模型调用需要 requests：{exc}") from exc
        self._session = requests.Session()
        return self._session

    def _post_chat(self, messages: Sequence[Dict[str, str]]) -> Any:
        """发一次 chat/completions 请求；HTTP/协议异常映射为稳定错误码。"""
        session = self._http_session()
        body = {
            "model": self.config.model,
            "messages": list(messages),
            "temperature": 0,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "fault_facts", "strict": True, "schema": FACTS_SCHEMA},
            },
        }
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        try:
            response = session.post(
                f"{self.config.base_url.rstrip('/')}/chat/completions",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                timeout=(self.config.connect_timeout_s, self.config.timeout_s),
            )
        except Exception as exc:
            text = str(exc).lower()
            if "timeout" in text or "timed out" in text:
                raise ModelGatewayError("MODEL_TIMEOUT", f"模型调用超时：{exc}") from exc
            raise ModelGatewayError("MODEL_UNREACHABLE", f"模型服务不可达：{exc}") from exc

        status = getattr(response, "status_code", 200)
        if status == 401:
            # 401 立即停并报「凭据无效」，不得报成「无历史」，不重试
            raise ModelGatewayError("CREDENTIAL_INVALID", "模型凭据无效（401），请检查 MODEL_API_KEY")
        if status == 403:
            raise ModelGatewayError("CREDENTIAL_FORBIDDEN", "模型凭据被拒绝（403）")
        if status == 429 or status >= 500:
            raise ModelGatewayError(
                "MODEL_RATE_LIMITED" if status == 429 else "MODEL_SERVER_ERROR",
                f"模型服务返回可重试状态码 {status}",
            )
        if status >= 400:
            raise ModelGatewayError("MODEL_CLIENT_ERROR", f"模型服务返回 HTTP {status}（不可重试）")
        return response

    # -- 主入口 -------------------------------------------------------------

    def extract_facts(
        self,
        events: Sequence[Dict[str, Any]],
        *,
        batch_ref: str = "",
    ) -> ModelCallResult:
        """单遍抽取：错误流水 → 结构化故障事实（候选，交人工确认）。

        模型输出永不自动写回、永不自动推进状态——本方法只返回候选事实与降级标记。
        """
        started = self._clock()
        request_id = f"req-{uuid.uuid4().hex[:12]}"
        input_redacted = self._build_input(events)
        input_digest = _digest(json.dumps(input_redacted, ensure_ascii=False))

        messages: List[Dict[str, str]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(input_redacted, ensure_ascii=False)},
        ]

        attempts = 0  # 已发出的请求数（含失败）；max_retries=2 ⇒ 最多 1+2=3 次
        schema_valid: Optional[bool] = None
        last_error: Optional[ModelGatewayError] = None
        content: str = ""
        response_id = ""

        # 阶段 1：可重试传输错误（429/5xx/超时）指数退避重试 ≤ max_retries；
        # 不可重试错误（401/403/其余 4xx/协议错）立即停。
        while True:
            attempts += 1
            try:
                response = self._post_chat(messages)
                payload = _safe_json(response)
                response_id = str(payload.get("id", "") or request_id)
                content = _extract_content(payload)
                break
            except ModelGatewayError as exc:
                last_error = exc
                # 规格口径：429 与 5xx 退避重试 ≤2 次；超时/401/其余 4xx 不重试
                # （总超时 30s 预算内不再纠缠，直接降级跑确定性匹配）。
                retryable = exc.error_code in ("MODEL_RATE_LIMITED", "MODEL_SERVER_ERROR")
                if not retryable or attempts > self.config.max_retries:
                    return self._degraded_result(
                        request_id, response_id or request_id, input_redacted, input_digest,
                        started, attempts, schema_valid, exc.error_code, exc.message,
                    )
                self._sleep(RETRY_BACKOFF_BASE_S * (2 ** (attempts - 1)))

        # 阶段 2：schema 校验失败重试 1 次（带纠错提示），仍失败则降级并落原因
        validated = False
        for schema_attempt in range(2):
            facts, validation_error = _validate_facts(content)
            schema_valid = validation_error is None
            if validation_error is None:
                validated = True
                break
            if schema_attempt == 0:
                messages = messages + [
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": REMEDIATION_PROMPT.format(error=validation_error)},
                ]
                try:
                    attempts += 1
                    response = self._post_chat(messages)
                    payload = _safe_json(response)
                    content = _extract_content(payload)
                    continue
                except ModelGatewayError as exc:
                    last_error = exc
                    return self._degraded_result(
                        request_id, response_id, input_redacted, input_digest,
                        started, attempts, False, exc.error_code, exc.message,
                    )
            else:
                last_error = ModelGatewayError("SCHEMA_INVALID", f"模型输出 schema 校验失败：{validation_error}")

        if not validated:
            assert last_error is not None
            return self._degraded_result(
                request_id, response_id, input_redacted, input_digest,
                started, attempts, False, last_error.error_code, last_error.message,
            )

        duration_ms = int((self._clock() - started) * 1000)
        audit = AuditRecord(
            request_id=response_id or request_id,
            model=self.config.model,
            input_digest=input_digest,
            input_summary_redacted=input_redacted[:200],
            output_summary_redacted=redact_text(json.dumps(facts, ensure_ascii=False))[:200],
            duration_ms=duration_ms,
            degraded=False,
            schema_valid=True,
            attempts=attempts,
        )
        self._audit_sink(audit)
        return ModelCallResult(ok=True, degraded=False, facts=facts, audit=audit)

    # -- 内部 ---------------------------------------------------------------

    def _degraded_result(
        self,
        request_id: str,
        response_id: str,
        input_redacted: List[Dict[str, Any]],
        input_digest: str,
        started: float,
        attempts: int,
        schema_valid: Optional[bool],
        error_code: str,
        error_message: str,
    ) -> ModelCallResult:
        """降级：模型不可用 → 业务层只跑确定性匹配、禁用写回、不推进状态。"""
        duration_ms = int((self._clock() - started) * 1000)
        audit = AuditRecord(
            request_id=response_id or request_id,
            model=self.config.model,
            input_digest=input_digest,
            input_summary_redacted=redact_text(json.dumps(input_redacted, ensure_ascii=False))[:200],
            output_summary_redacted="",
            duration_ms=duration_ms,
            degraded=True,
            schema_valid=schema_valid,
            error_code=error_code,
            error_message=error_message,
            attempts=attempts,
        )
        self._audit_sink(audit)
        logger.warning("模型降级（%s）：%s", error_code, error_message[:120])
        return ModelCallResult(
            ok=False,
            degraded=True,
            facts=[],
            error_code=error_code,
            error_message=error_message,
            audit=audit,
        )

    @staticmethod
    def _build_input(events: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """抽取输入：只给模型必要字段，且先过脱敏（不落患者可识别明细）。"""
        payload: List[Dict[str, Any]] = []
        for event in events:
            payload.append({
                "event_time": event.get("event_time", ""),
                "interface_code": event.get("interface_code", ""),
                "caller_system": event.get("caller_system", ""),
                "raw_error_code": event.get("raw_error_code", ""),
                "error_text": redact_text(str(event.get("error_text", ""))),
                "payload_shape": event.get("payload_shape", ""),
            })
        return payload


class ModelGatewayError(RuntimeError):
    """模型调用失败：带稳定错误码（CREDENTIAL_INVALID / MODEL_TIMEOUT / ...）。"""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message


def _digest(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _safe_json(response: Any) -> Dict[str, Any]:
    try:
        payload = response.json()
    except Exception as exc:
        raise ModelGatewayError("MODEL_PROTOCOL_ERROR", f"模型响应不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise ModelGatewayError("MODEL_PROTOCOL_ERROR", f"模型响应结构错误：{type(payload).__name__}")
    return payload


def _extract_content(payload: Dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise ModelGatewayError("MODEL_PROTOCOL_ERROR", "模型响应缺 choices[0]")
    message = choices[0].get("message") or {}
    content = message.get("content", "")
    if not isinstance(content, str) or not content.strip():
        raise ModelGatewayError("MODEL_PROTOCOL_ERROR", "模型响应 content 为空")
    return content


def _validate_facts(content: str):
    """JSON Schema 校验；返回 (facts, 校验错误说明)。"""
    import jsonschema

    text = content.strip()
    # 容错：模型偶尔包 markdown 代码块
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return [], f"输出不是合法 JSON：{exc}"
    try:
        jsonschema.validate(instance=payload, schema=FACTS_SCHEMA)
    except jsonschema.ValidationError as exc:
        return [], f"schema 校验失败：{exc.message}"
    except jsonschema.SchemaError as exc:  # pragma: no cover - schema 本身写死
        return [], f"schema 配置错误：{exc.message}"
    facts = payload.get("facts") or []
    # confidence 收敛到 0–1（类型已由 schema 约束，这里做数值边界兜底）
    for fact in facts:
        conf = fact.get("confidence")
        if isinstance(conf, (int, float)):
            fact["confidence"] = max(0.0, min(1.0, float(conf)))
    return facts, None
