"""写回失败语义与退避重试（任务 47）：409 / 422 / 超时 / 部分成功。

失败必须可观测、可复核，**不得静默改数据**：

- **409 在途**：等待后重查同键记录（同一幂等键重发，ITSM 返回既有回执或继续在途），
  而不是再发一张单；等待次数封顶；
- **422 同键异指纹**：批次输入变化，报错并要求人工复核，**不自动重投**；
- **超时/限流/5xx**：指数退避重试 ≤2 次（重投带原幂等键，键不变）；
- **部分成功**：批量写回时成功条目登记（回执入库 + 事实追加 + 状态推进），
  失败条目进失败清单；两者计数都进运行摘要；
- **所有失败写操作账**：错误码、请求 id、耗时、重试次数一个不落。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

from ifh.writeback.idempotency import (
    ERR_FINGERPRINT_CONFLICT,
    ERR_KEY_IN_FLIGHT,
    IdempotencyConflict,
    IdempotencyStore,
    compute_fingerprint,
)
from ifh.writeback.itsm_client import (
    ERR_409_IN_FLIGHT,
    ItsmClientError,
    RETRYABLE_ERROR_CODES,
)

_CST = timezone(timedelta(hours=8))

#: 退避重试上限（≤2 次）与指数退避基数（秒）。
MAX_RETRIES = 2
RETRY_BACKOFF_BASE_S = 0.5

#: 409 在途等待的重查上限（等待后重查同键，不是再发一张单）。
IN_FLIGHT_RECHECK_LIMIT = 3
IN_FLIGHT_WAIT_S = 0.2


def _now() -> str:
    return datetime.now(_CST).isoformat()


@dataclass
class WritebackAttempt:
    """一次写回（含重试）的完整留痕：操作账字段齐备。"""

    request_id: str
    outcome: str  # 成功 / 失败 / 在途封顶 / 人工复核
    error_code: str = ""
    message: str = ""
    receipt_id: str = ""
    attempts: int = 0
    duration_ms: int = 0
    idempotency_key: str = ""
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "outcome": self.outcome,
            "error_code": self.error_code,
            "message": self.message,
            "receipt_id": self.receipt_id,
            "attempts": self.attempts,
            "duration_ms": self.duration_ms,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at,
        }


class WritebackRetrier:
    """单条写回的退避重试与失败语义（409 重查 / 422 人工 / 超时退避）。"""

    def __init__(
        self,
        client: Any,
        idempotency_store: IdempotencyStore,
        *,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = MAX_RETRIES,
        in_flight_limit: int = IN_FLIGHT_RECHECK_LIMIT,
    ) -> None:
        self.client = client
        self.idempotency = idempotency_store
        self._sleep = sleep
        self.max_retries = max_retries
        self.in_flight_limit = in_flight_limit

    def writeback(self, body: Dict[str, Any], idempotency_key: str, *,
                  operator: str = "") -> WritebackAttempt:
        """写回一条：幂等占键 → 出站（退避重试 ≤2）→ 回执完成/失败留痕。

        所有失败都返回带错误码/请求 id/耗时/重试次数的留痕（由调用方落操作账）。
        """
        started = time.perf_counter()
        request_id = f"wb-{uuid.uuid4().hex[:12]}"
        fingerprint = compute_fingerprint(body)

        # 幂等占键：在途/异指纹/重放各有语义（本地唯一约束先于出站）
        try:
            begin = self.idempotency.begin(idempotency_key, fingerprint, operator=operator)
        except IdempotencyConflict as exc:
            return WritebackAttempt(
                request_id=request_id,
                outcome="人工复核" if exc.error_code == ERR_FINGERPRINT_CONFLICT else "在途封顶",
                error_code=exc.error_code,
                message=exc.message,
                attempts=0,
                duration_ms=int((time.perf_counter() - started) * 1000),
                idempotency_key=idempotency_key,
            )

        if begin.outcome == "replayed":
            return WritebackAttempt(
                request_id=request_id, outcome="成功",
                message=f"见键已完成：重放回执号 {begin.receipt_id}，未发第二张单",
                receipt_id=begin.receipt_id, attempts=0,
                duration_ms=int((time.perf_counter() - started) * 1000),
                idempotency_key=idempotency_key,
            )

        # 出站：可重试错误（超时/429/5xx）指数退避 ≤2 次，重投带原幂等键
        attempts = 0
        in_flight_rechecks = 0
        last_error: Optional[ItsmClientError] = None
        while True:
            attempts += 1
            try:
                response = self.client.create_incident(body, idempotency_key)
                receipt_id = str(response.get("receipt_id") or "").strip()
                if receipt_id:
                    self.idempotency.complete(idempotency_key, receipt_id)
                    return WritebackAttempt(
                        request_id=request_id, outcome="成功",
                        message="写回成功", receipt_id=receipt_id, attempts=attempts,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                        idempotency_key=idempotency_key,
                    )
                # 2xx 但无回执号：不臆造存储确认
                last_error = ItsmClientError("ITSM_NO_RECEIPT", "响应未含回执号")
                self.idempotency.fail(idempotency_key, "ITSM_NO_RECEIPT")
                break
            except ItsmClientError as exc:
                last_error = exc
                if exc.error_code == ERR_409_IN_FLIGHT:
                    # 409 在途：等待后重查同键（同一幂等键重发），不是再发一张单
                    in_flight_rechecks += 1
                    if in_flight_rechecks > self.in_flight_limit:
                        break
                    self._sleep(IN_FLIGHT_WAIT_S)
                    continue
                if exc.error_code in RETRYABLE_ERROR_CODES and attempts <= self.max_retries:
                    # 指数退避重试 ≤2 次，重投带原幂等键
                    self._sleep(RETRY_BACKOFF_BASE_S * (2 ** (attempts - 1)))
                    continue
                break

        # 失败留痕（错误码/请求 id/耗时/重试次数齐备）
        self.idempotency.fail(idempotency_key, last_error.error_code if last_error else "UNKNOWN")
        return WritebackAttempt(
            request_id=request_id,
            outcome="失败",
            error_code=last_error.error_code if last_error else "UNKNOWN",
            message=last_error.message if last_error else "未知失败",
            attempts=attempts,
            duration_ms=int((time.perf_counter() - started) * 1000),
            idempotency_key=idempotency_key,
        )


@dataclass
class BatchSummary:
    """批量写回运行摘要：成功/失败计数都出现，不报喜不报忧。"""

    total: int = 0
    succeeded: int = 0
    failed: int = 0
    replayed: int = 0
    manual_review: int = 0
    attempts: List[WritebackAttempt] = field(default_factory=list)

    def summary(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "replayed": self.replayed,
            "manual_review": self.manual_review,
            "total_attempts": sum(a.attempts for a in self.attempts),
        }


class WritebackBatchRunner:
    """批量写回：部分成功时成功条目登记、失败条目进失败清单。"""

    def __init__(self, retrier: WritebackRetrier, store: Any = None) -> None:
        self.retrier = retrier
        self.store = store  # EvidenceStore（操作账落痕用）；None 时只返回留痕

    def run_batch(
        self,
        items: Sequence[Dict[str, Any]],
        *,
        on_success: Optional[Callable[[Dict[str, Any], WritebackAttempt], None]] = None,
    ) -> BatchSummary:
        """逐条写回；``items`` 每项含 ``body`` / ``idempotency_key`` / ``operator``。

        ``on_success(item, attempt)`` 由主路径提供（回执入库 + 事实追加 + 状态推进）；
        失败条目进 ``summary.failed`` 清单并落操作账（错误码/请求 id/耗时/重试次数）。
        """
        summary = BatchSummary()
        for item in items:
            summary.total += 1
            attempt = self.retrier.writeback(
                item["body"], item["idempotency_key"], operator=item.get("operator", ""),
            )
            summary.attempts.append(attempt)
            if attempt.outcome == "成功":
                if attempt.receipt_id and not attempt.message.startswith("见键已完成"):
                    summary.succeeded += 1
                else:
                    summary.replayed += 1
                if on_success is not None:
                    on_success(item, attempt)
            elif attempt.outcome == "人工复核":
                summary.manual_review += 1
                summary.failed += 1
            else:
                summary.failed += 1
            # 所有失败写操作账
            if attempt.outcome != "成功" and self.store is not None:
                self.store.log_writeback_op({
                    "action": "writeback",
                    "object_type": "cluster",
                    "object_id": str(item.get("cluster_id", attempt.idempotency_key[:12])),
                    "result": "失败",
                    "error_code": attempt.error_code,
                    "operator": item.get("operator", ""),
                    "idempotency_key": attempt.idempotency_key,
                    "request_id": attempt.request_id,
                    "duration_ms": attempt.duration_ms,
                    "attempts": attempt.attempts,
                    "detail": attempt.message,
                    "created_at": attempt.created_at,
                })
        return summary