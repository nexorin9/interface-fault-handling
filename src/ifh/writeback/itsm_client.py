"""ITSM REST 真实出站客户端（任务 46）：真实协议 + 真实字段规范 + 凭据位。

写回走真实协议（spec.md §2.2，本轮即落盘）：

- ``POST {ITSM_BASE_URL}/api/v1/incidents``；
- ``Authorization: Bearer $ITSM_TOKEN``；
- ``Idempotency-Key`` 头（重投带原幂等键）；
- 请求体 11 字段严格按 spec §2.2（``mainpath.ITSM_BODY_FIELDS`` 写死，
  客户端不增删不改字段）；
- 凭据只从环境变量读（``ITSM_BASE_URL`` / ``ITSM_TOKEN`` / 可选
  ``ITSM_TIMEOUT_S`` 默认 30s），**缺失即启动报错并给出配置指引**——
  缺配置位等于没法落生产，不静默跳过；
- 解析响应回执号（``receipt_id``）与返回错误码；回执号落事实层由主路径完成；
- **请求体与响应体都不落患者可识别明细**：响应 message 过脱敏后才进返回值，
  客户端不打印、不日志完整响应体。

错误语义（稳定错误码，任务 47 的退避重试按此分流）：

- 2xx → 解析回执号；
- 409 → ``ITSM_409_IN_FLIGHT``（在途冲突，等待后重查同键而不是再发一张单）；
- 422 → ``ITSM_422_FINGERPRINT``（同键异指纹，批次输入变化，人工复核不自动重投）；
- 401/403 → ``ITSM_CREDENTIAL_INVALID``（报「凭据无效」而非「无历史」）；
- 429/5xx → ``ITSM_RATE_LIMITED`` / ``ITSM_SERVER_ERROR``（可重试）；
- 其余 4xx → ``ITSM_CLIENT_ERROR``（直接失败落操作账）；
- 响应非 JSON / 结构错误 → ``ITSM_PROTOCOL_ERROR``。
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from ifh.redaction import redact_text

#: 凭据位环境变量（只从环境变量读，无硬编码）。
ENV_BASE_URL = "ITSM_BASE_URL"
ENV_TOKEN = "ITSM_TOKEN"
ENV_TIMEOUT_S = "ITSM_TIMEOUT_S"

DEFAULT_TIMEOUT_S = 30.0
CONNECT_TIMEOUT_S = 5.0

#: 出站路径（spec §2.2）。
INCIDENTS_PATH = "/api/v1/incidents"

#: 稳定错误码。
ERR_CONFIG_MISSING = "ITSM_CONFIG_MISSING"
ERR_409_IN_FLIGHT = "ITSM_409_IN_FLIGHT"
ERR_422_FINGERPRINT = "ITSM_422_FINGERPRINT"
ERR_CREDENTIAL_INVALID = "ITSM_CREDENTIAL_INVALID"
ERR_RATE_LIMITED = "ITSM_RATE_LIMITED"
ERR_SERVER_ERROR = "ITSM_SERVER_ERROR"
ERR_CLIENT_ERROR = "ITSM_CLIENT_ERROR"
ERR_PROTOCOL_ERROR = "ITSM_PROTOCOL_ERROR"
ERR_TIMEOUT = "ITSM_TIMEOUT"
ERR_UNREACHABLE = "ITSM_UNREACHABLE"

#: 可重试错误码（任务 47 退避重试 ≤2 次，重投带原幂等键）。
RETRYABLE_ERROR_CODES = frozenset((ERR_RATE_LIMITED, ERR_SERVER_ERROR, ERR_TIMEOUT))


class ItsmConfigError(RuntimeError):
    """凭据位缺失：启动即报错并给出配置指引。"""


class ItsmClientError(RuntimeError):
    """出站失败：带稳定错误码与脱敏后的可读说明。"""

    def __init__(self, error_code: str, message: str, *, status_code: int = 0) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.status_code = status_code


class ItsmRestClient:
    """ITSM REST 客户端（实现 ``mainpath.ItsmClient`` 契约）。"""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout_s: Optional[float] = None,
        session: Optional[Any] = None,
    ) -> None:
        self.base_url = (base_url if base_url is not None else os.environ.get(ENV_BASE_URL, "")).strip()
        self.token = (token if token is not None else os.environ.get(ENV_TOKEN, "")).strip()
        if timeout_s is not None:
            self.timeout_s = timeout_s
        else:
            raw = os.environ.get(ENV_TIMEOUT_S, "").strip()
            try:
                self.timeout_s = float(raw) if raw else DEFAULT_TIMEOUT_S
            except ValueError:
                self.timeout_s = DEFAULT_TIMEOUT_S
        self._session = session
        missing = [name for name, value in ((ENV_BASE_URL, self.base_url), (ENV_TOKEN, self.token)) if not value]
        if missing:
            raise ItsmConfigError(
                f"缺少 ITSM 凭据环境变量：{'、'.join(missing)}；"
                f"请配置 {ENV_BASE_URL}（院内 ITSM 基址）与 {ENV_TOKEN}（Bearer 令牌），"
                "凭据只从环境变量读、不写入代码与日志——缺配置位等于没法落生产",
            )

    # -- 契约实现 -----------------------------------------------------------

    def create_incident(self, body: Dict[str, Any], idempotency_key: str) -> Dict[str, Any]:
        """写回一张故障单；返回 {receipt_id, status_code, error_code, message}。

        请求体字段由主路径按 spec §2.2 组装（11 字段），客户端原样透传不增删；
        ``Idempotency-Key`` 头带原幂等键（重投不变）。
        """
        if not idempotency_key:
            raise ItsmClientError(ERR_PROTOCOL_ERROR, "写回必须带幂等键：重投须带原幂等键")
        session = self._http_session()
        url = f"{self.base_url.rstrip('/')}{INCIDENTS_PATH}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
        }
        try:
            response = session.post(
                url,
                json=body,
                headers=headers,
                timeout=(CONNECT_TIMEOUT_S, self.timeout_s),
            )
        except Exception as exc:
            text = str(exc).lower()
            if "timeout" in text or "timed out" in text:
                raise ItsmClientError(ERR_TIMEOUT, f"ITSM 请求超时：{exc}") from exc
            raise ItsmClientError(ERR_UNREACHABLE, f"ITSM 不可达：{exc}") from exc

        status = int(getattr(response, "status_code", 0))
        payload = self._safe_json(response)

        if 200 <= status < 300:
            receipt_id = self._extract_receipt_id(payload)
            message = redact_text(str(payload.get("message", "")))[:200]
            return {
                "receipt_id": receipt_id,
                "status_code": status,
                "error_code": "" if receipt_id else "ITSM_NO_RECEIPT",
                "message": message or ("受理成功" if receipt_id else "响应未含回执号"),
            }

        # 非 2xx：映射稳定错误码（message 脱敏后才进返回值）
        message = redact_text(str(payload.get("message", "")))[:200]
        if status == 409:
            raise ItsmClientError(ERR_409_IN_FLIGHT, f"ITSM 在途冲突（409）：{message}", status_code=status)
        if status == 422:
            raise ItsmClientError(ERR_422_FINGERPRINT, f"ITSM 指纹冲突（422）：{message}", status_code=status)
        if status in (401, 403):
            # R8：凭据失效报「凭据无效」，不得混同为「无历史/无先例」
            raise ItsmClientError(
                ERR_CREDENTIAL_INVALID,
                f"ITSM 凭据无效（{status}）：请检查 {ENV_TOKEN} 配置与令牌有效期",
                status_code=status,
            )
        if status == 429:
            raise ItsmClientError(ERR_RATE_LIMITED, f"ITSM 限流（429）：{message}", status_code=status)
        if status >= 500:
            raise ItsmClientError(ERR_SERVER_ERROR, f"ITSM 服务端错误（{status}）：{message}", status_code=status)
        raise ItsmClientError(ERR_CLIENT_ERROR, f"ITSM 返回 HTTP {status}：{message}", status_code=status)

    # -- 内部 ---------------------------------------------------------------

    def _http_session(self) -> Any:
        if self._session is not None:
            return self._session
        try:
            import requests  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover
            raise ItsmConfigError(f"ITSM 出站需要 requests：{exc}") from exc
        self._session = requests.Session()
        return self._session

    @staticmethod
    def _safe_json(response: Any) -> Dict[str, Any]:
        try:
            payload = response.json()
        except Exception as exc:
            raise ItsmClientError(
                ERR_PROTOCOL_ERROR, f"ITSM 响应不是合法 JSON：{exc}",
            ) from exc
        if not isinstance(payload, dict):
            raise ItsmClientError(
                ERR_PROTOCOL_ERROR, f"ITSM 响应结构错误：{type(payload).__name__}",
            )
        return payload

    @staticmethod
    def _extract_receipt_id(payload: Dict[str, Any]) -> str:
        """回执号解析：兼容顶层 receipt_id 与 data.receipt_id 两种常见形态。"""
        direct = str(payload.get("receipt_id") or "").strip()
        if direct:
            return direct
        data = payload.get("data")
        if isinstance(data, dict):
            return str(data.get("receipt_id") or "").strip()
        return ""

    def describe(self) -> Dict[str, Any]:
        """自检信息（doctor 命令用）：只报「是否配置」，不报值。"""
        return {
            "base_url_configured": bool(self.base_url),
            "token_configured": bool(self.token),
            "timeout_s": self.timeout_s,
            "endpoint": f"{self.base_url.rstrip('/')}{INCIDENTS_PATH}" if self.base_url else "",
        }