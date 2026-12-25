"""幂等键计算与本地去重表（任务 45）。

见 ``writeback/__init__.py`` 的幂等纪律。本模块提供：

- ``compute_idempotency_key``：规范化幂等键（字段顺序/分隔符/空值口径写死）；
- ``compute_fingerprint``：请求体指纹（sha256，422 判定用）；
- ``IdempotencyStore``：本地去重表读写（begin/complete/fail/get），
  唯一约束 + 状态机（在途/已完成/失败）+ 并发安全（SQLite 事务）。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

_CST = timezone(timedelta(hours=8))

#: 去重表状态。
STATE_IN_FLIGHT = "在途"
STATE_COMPLETED = "已完成"
STATE_FAILED = "失败"

#: 稳定错误码（落操作账与运行摘要）。
ERR_KEY_IN_FLIGHT = "IDEMPOTENCY_409_IN_FLIGHT"
ERR_FINGERPRINT_CONFLICT = "IDEMPOTENCY_422_FINGERPRINT"


def _now() -> str:
    return datetime.now(_CST).isoformat()


def compute_idempotency_key(
    interface_code: str,
    error_code: str,
    payload_digest: str,
    batch_date: str,
) -> str:
    """幂等键 = sha256(interface_code|error_code|payload_digest|batch_date)。

    规范化口径（写死，改动须记 progress.txt）：

    - 字段顺序固定：接口码 → 错误码 → 报文摘要 → 批次日期；
    - 分隔符固定 ``|``；
    - 空值以空串参与（不跳过、不占位符替换——口径唯一才谈得上幂等）；
    - 取值先 strip（首尾空白不参与键），内部不做大小写归一
      （接口码/错误码院内统一大写口径由采集层保证）。
    """
    seed = "|".join([
        (interface_code or "").strip(),
        (error_code or "").strip(),
        (payload_digest or "").strip(),
        (batch_date or "").strip(),
    ])
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def compute_fingerprint(body: Dict[str, Any]) -> str:
    """请求体指纹：字段排序后 json 序列化取 sha256（同内容同指纹，键序不影响）。"""
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class IdempotencyConflict(RuntimeError):
    """幂等冲突：在途（409 语义）或指纹不同（422 语义）。"""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message


@dataclass
class BeginResult:
    """begin() 的结果。"""

    outcome: str  # "started" / "replayed"
    idempotency_key: str
    receipt_id: str = ""
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "outcome": self.outcome,
            "idempotency_key": self.idempotency_key,
            "receipt_id": self.receipt_id,
            "message": self.message,
        }


class IdempotencyStore:
    """本地去重表（``idempotency_keys``，唯一约束先于出站调用）。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        row = self.connection.execute(
            "SELECT * FROM idempotency_keys WHERE idempotency_key = ?", (key,),
        ).fetchone()
        return dict(row) if row else None

    def begin(self, key: str, fingerprint: str, *, operator: str = "") -> BeginResult:
        """提交前占键：在途→拒（409）；键存在指纹不同→422；已完成→重放回执；
        失败→允许同键同指纹重试（状态回到在途）；无键→落一条在途。

        并发安全：INSERT 撞唯一约束（IntegrityError）即按「已存在」分支处理，
        同键并发提交只落一条。
        """
        existing = self.get(key)
        if existing is not None:
            if existing["fingerprint"] != fingerprint:
                raise IdempotencyConflict(
                    ERR_FINGERPRINT_CONFLICT,
                    f"幂等键已存在但请求体指纹不同（在途/已完成/失败均不自动重投）："
                    f"键 {key[:12]}… 状态 {existing['state']}——批次输入变了，报 422 交人工复核",
                )
            if existing["state"] == STATE_COMPLETED:
                return BeginResult(
                    outcome="replayed", idempotency_key=key,
                    receipt_id=existing["receipt_id"],
                    message=f"见键已完成：重放回执号 {existing['receipt_id']}，不再发第二张单",
                )
            if existing["state"] == STATE_IN_FLIGHT:
                raise IdempotencyConflict(
                    ERR_KEY_IN_FLIGHT,
                    f"幂等键在途（{key[:12]}…）：等待前一次出站结果，拒绝重复提交（409 语义）",
                )
            # STATE_FAILED：同键同指纹允许重试
            self.connection.execute(
                """
                UPDATE idempotency_keys
                SET state = ?, attempts = attempts + 1, updated_at = ?, operator = ?
                WHERE idempotency_key = ?
                """,
                (STATE_IN_FLIGHT, _now(), operator, key),
            )
            self.connection.commit()
            return BeginResult(outcome="started", idempotency_key=key,
                               message="失败键同指纹重试：状态回到在途")

        try:
            self.connection.execute(
                """
                INSERT INTO idempotency_keys (
                    idempotency_key, fingerprint, state, receipt_id, error_code,
                    operator, attempts, created_at, updated_at
                ) VALUES (?, ?, ?, '', '', ?, 1, ?, ?)
                """,
                (key, fingerprint, STATE_IN_FLIGHT, operator, _now(), _now()),
            )
            self.connection.commit()
        except sqlite3.IntegrityError as exc:
            # 并发同键：唯一约束拦下后到者，按已存在分支处理
            self.connection.rollback()
            return self._concurrent_conflict(key, fingerprint, exc)
        return BeginResult(outcome="started", idempotency_key=key, message="新键占位：在途")

    def _concurrent_conflict(self, key: str, fingerprint: str,
                             original: Exception) -> BeginResult:
        existing = self.get(key)
        if existing is None:  # pragma: no cover - 唯一约束冲突后必可读到
            raise IdempotencyConflict(ERR_KEY_IN_FLIGHT, f"幂等键并发冲突：{key[:12]}…") from original
        if existing["fingerprint"] != fingerprint:
            raise IdempotencyConflict(
                ERR_FINGERPRINT_CONFLICT,
                f"幂等键已存在但请求体指纹不同（并发冲突分支）：键 {key[:12]}…",
            ) from original
        if existing["state"] == STATE_COMPLETED:
            return BeginResult(
                outcome="replayed", idempotency_key=key,
                receipt_id=existing["receipt_id"],
                message=f"并发分支见键已完成：重放回执号 {existing['receipt_id']}",
            )
        raise IdempotencyConflict(
            ERR_KEY_IN_FLIGHT,
            f"幂等键在途（并发冲突分支）：{key[:12]}…",
        ) from original

    def complete(self, key: str, receipt_id: str) -> None:
        """出站成功：落回执号，状态→已完成。"""
        if not receipt_id:
            raise ValueError("完成态必须带回执号：不凭本地状态假装已落库")
        cursor = self.connection.execute(
            """
            UPDATE idempotency_keys
            SET state = ?, receipt_id = ?, updated_at = ?
            WHERE idempotency_key = ?
            """,
            (STATE_COMPLETED, receipt_id, _now(), key),
        )
        self.connection.commit()
        if cursor.rowcount != 1:
            raise KeyError(f"幂等键 {key[:12]}… 不在去重表，无法完成")

    def fail(self, key: str, error_code: str) -> None:
        """出站失败：状态→失败（允许同键同指纹重试），错误码留痕。"""
        self.connection.execute(
            """
            UPDATE idempotency_keys
            SET state = ?, error_code = ?, updated_at = ?
            WHERE idempotency_key = ?
            """,
            (STATE_FAILED, error_code, _now(), key),
        )
        self.connection.commit()

    def count(self) -> int:
        row = self.connection.execute("SELECT COUNT(*) AS n FROM idempotency_keys").fetchone()
        return int(row["n"])