"""状态机六态与非法迁移拒绝（状态由谁推进必须写死）。

业务状态六态（spec.md §4 / models.FactState）：

    采集 ──▶ 归簇 ──▶ 待确认 ──▶ 已登记(持回执号) ──▶ 已闭环 ──▶ 被复用

硬纪律：

- **状态只由人工确认推进**：模型与程序都不得自动推进——迁移请求必须带合法
  工号操作人，``actor`` 缺失/为模型标识一律拒绝（``MODEL_AUTO_TRANSITION``）；
- **非法迁移一律拒绝并落操作账**：未确认直接到已登记、已闭环后再退回、
  跳级（待确认→已闭环）等都不在合法迁移表内（``INVALID_TRANSITION``）；
- **缺字段不得闭环**（R3，国卫医发〔2018〕8 号十八（二）第 7 条责任管理与
  追溯机制）：处置人 / 确认时间 / 回执号 / 依据出处四缺一即拒绝
  （``MISSING_CLOSURE_FIELDS``）；
- **只增不改的事实层不动状态列**：迁移以操作账事件追加（事件溯源口径），
  事实的当前状态 = 最近一次成功迁移，无迁移时回落采集时状态；
- **采集中断旁支**：批次级三态（已采到/采集中断/尚未采集）；中断时未处理
  流水**挂起不丢**，恢复后补处理；中断期间发生的事**不追补**（照源产品
  pause/resume 语义：「Pending packets are held while paused, not expired」
  ＋「nothing that happened while paused is retroactively captured」）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ifh.models import CollectState, FactState
from ifh.redaction import is_valid_staff_id

_CST = timezone(timedelta(hours=8))

#: 合法迁移表（状态由谁推进写死在此；改动须记 progress.txt）。
LEGAL_TRANSITIONS: Dict[FactState, Set[FactState]] = {
    FactState.COLLECTED: {FactState.CLUSTERED},
    FactState.CLUSTERED: {FactState.PENDING_CONFIRM},
    FactState.PENDING_CONFIRM: {FactState.REGISTERED},
    FactState.REGISTERED: {FactState.CLOSED},
    FactState.CLOSED: {FactState.REUSED},
    FactState.REUSED: set(),  # 终态
}

#: 迁移错误码（落操作账的稳定口径）。
ERR_INVALID_TRANSITION = "INVALID_TRANSITION"
ERR_MISSING_CLOSURE_FIELDS = "MISSING_CLOSURE_FIELDS"
ERR_MODEL_AUTO_TRANSITION = "MODEL_AUTO_TRANSITION"
ERR_INVALID_ACTOR = "INVALID_ACTOR"
ERR_UNKNOWN_STATE = "UNKNOWN_STATE"

#: 闭环必备字段（R3）：处置人 / 确认时间 / 回执号 / 依据出处。
CLOSURE_REQUIRED_FIELDS: Tuple[str, ...] = ("handled_by", "confirmed_at", "receipt_id", "evidence_refs")

#: 模型自动推进的标识（出现即拒——模型永不自动写回、永不自动推进状态）。
_MODEL_ACTOR_MARKERS = ("model", "llm", "gateway", "auto", "system", "程序", "模型", "系统")


def is_human_actor(actor: str) -> bool:
    """操作人是否为合法的人工工号：非空、工号格式、且不是模型/程序标识。

    注意 ``is_valid_staff_id("model")`` 会通过（纯字母），所以模型标识必须
    单独挡——写回与状态迁移共用这道闸。
    """
    text = (actor or "").strip()
    if not text:
        return False
    lowered = text.lower()
    if any(marker in lowered for marker in _MODEL_ACTOR_MARKERS):
        return False
    return is_valid_staff_id(text)


def _now() -> str:
    return datetime.now(_CST).isoformat()


@dataclass(frozen=True)
class TransitionRequest:
    """一次状态迁移请求（必须带操作人工号与时间）。"""

    fact_id: str
    from_state: str
    to_state: str
    actor: str = ""
    handled_by: str = ""
    confirmed_at: str = ""
    receipt_id: str = ""
    evidence_refs: Tuple[Tuple[str, int], ...] = ()
    at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "actor": self.actor,
            "handled_by": self.handled_by,
            "confirmed_at": self.confirmed_at,
            "receipt_id": self.receipt_id,
            "evidence_refs": [list(ref) for ref in self.evidence_refs],
            "at": self.at,
        }


@dataclass
class TransitionResult:
    """迁移结果：成功/拒绝 + 错误码 + 可核对说明 + 操作账留痕。"""

    ok: bool
    error_code: str = ""
    message: str = ""
    request: Optional[TransitionRequest] = None
    audited: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok, "error_code": self.error_code, "message": self.message,
            "request": self.request.to_dict() if self.request else None,
            "audited": self.audited,
        }


class StateMachine:
    """业务状态机：迁移校验 + 操作账留痕 + 当前状态推导。

    ``store`` 提供时迁移与拒绝都落 ``writeback_ops`` 操作账（只增）；
    不提供时退化为纯校验（单测用）。
    """

    def __init__(self, store: Any = None) -> None:
        self.store = store

    # -- 校验 ---------------------------------------------------------------

    def validate(self, request: TransitionRequest) -> Tuple[bool, str, str]:
        """迁移校验；返回 (是否合法, 错误码, 说明)。"""
        try:
            from_state = FactState(request.from_state)
            to_state = FactState(request.to_state)
        except ValueError:
            return False, ERR_UNKNOWN_STATE, \
                f"未知状态：{request.from_state!r} → {request.to_state!r}"

        # 操作人写死：模型与程序不得自动推进
        actor = (request.actor or "").strip()
        if not actor:
            return False, ERR_MODEL_AUTO_TRANSITION, \
                "状态迁移必须带操作人工号：模型与程序都不得自动推进状态"
        if any(marker in actor.lower() for marker in _MODEL_ACTOR_MARKERS):
            return False, ERR_MODEL_AUTO_TRANSITION, \
                f"操作人 {actor!r} 疑似模型/程序标识：模型输出永不自动推进状态"
        if not is_valid_staff_id(actor):
            return False, ERR_INVALID_ACTOR, \
                "操作人必须是工号占位（只落工号不落姓名，含中文拒收）"

        # 合法迁移表
        if to_state not in LEGAL_TRANSITIONS[from_state]:
            allowed = "、".join(sorted(s.value for s in LEGAL_TRANSITIONS[from_state])) or "（终态）"
            return False, ERR_INVALID_TRANSITION, \
                f"非法迁移：{from_state.value} → {to_state.value}（{from_state.value} 只允许迁往：{allowed}）"

        # 已登记必须持回执号（写回成功拿回执号才算「已登记」，不凭本地状态假装）
        if to_state == FactState.REGISTERED and not (request.receipt_id or "").strip():
            return False, ERR_MISSING_CLOSURE_FIELDS, \
                "已登记(持回执号) 必须带 ITSM 回执号：写回成功拿回执号才算登记，不臆造存储确认"

        # R3：闭环四字段缺一不得推进
        if to_state == FactState.CLOSED:
            missing = []
            if not (request.handled_by or "").strip():
                missing.append("处置人")
            if not (request.confirmed_at or "").strip():
                missing.append("确认时间")
            if not (request.receipt_id or "").strip():
                missing.append("回执号")
            if not request.evidence_refs:
                missing.append("依据出处")
            if missing:
                return False, ERR_MISSING_CLOSURE_FIELDS, \
                    f"推进到已闭环缺少：{'、'.join(missing)}（R3 责任管理与追溯机制，国卫医发〔2018〕8 号十八（二）第 7 条）"

        return True, "", "合法迁移"

    # -- 迁移 ---------------------------------------------------------------

    def transition(self, request: TransitionRequest) -> TransitionResult:
        """执行迁移：校验 → 落操作账（成功与拒绝都留痕）→ 返回结果。"""
        request = TransitionRequest(**{**request.to_dict(), "at": request.at or _now()})
        ok, error_code, message = self.validate(request)
        result = TransitionResult(ok=ok, error_code=error_code, message=message, request=request)

        if self.store is not None:
            op_id = self.store.log_writeback_op({
                "action": "state_transition",
                "object_type": "fact",
                "object_id": request.fact_id,
                "result": "成功" if ok else "拒绝",
                "error_code": error_code,
                "operator": request.actor,
                "detail": json.dumps(request.to_dict(), ensure_ascii=False),
                "created_at": request.at,
            })
            result.audited = True
            result.message = f"{message}（操作账 {op_id}）" if ok else f"{message}（操作账 {op_id}）"
        return result

    def current_state(self, fact_id: str, fallback: str = FactState.COLLECTED.value) -> str:
        """事实当前状态 = 最近一次成功迁移的目标态；无迁移记录回落采集时状态。"""
        if self.store is None:
            return fallback
        rows = self.store.connect().execute(
            """
            SELECT detail FROM writeback_ops
            WHERE action = 'state_transition' AND object_type = 'fact' AND object_id = ?
              AND result = '成功'
            ORDER BY created_at DESC, rowid DESC LIMIT 1
            """,
            (fact_id,),
        ).fetchall()
        if not rows:
            return fallback
        try:
            detail = json.loads(rows[0]["detail"])
            return str(detail.get("to_state", fallback))
        except (json.JSONDecodeError, TypeError):
            return fallback

    def transition_history(self, fact_id: str) -> List[Dict[str, Any]]:
        """迁移历史（谁在何时把状态从哪推到哪、含拒绝记录）——审计可复核。"""
        if self.store is None:
            return []
        rows = self.store.connect().execute(
            """
            SELECT op_id, result, error_code, operator, created_at, detail
            FROM writeback_ops
            WHERE action = 'state_transition' AND object_type = 'fact' AND object_id = ?
            ORDER BY created_at, rowid
            """,
            (fact_id,),
        ).fetchall()
        history: List[Dict[str, Any]] = []
        for row in rows:
            entry = dict(row)
            try:
                entry["request"] = json.loads(entry.pop("detail"))
            except (json.JSONDecodeError, TypeError):
                entry["request"] = {}
            history.append(entry)
        return history


# ============================================================ 采集中断旁支（批次级）


@dataclass
class CollectorSession:
    """采集会话：批次三态 + 中断挂起 + 恢复补处理（不丢、不追补）。

    - ``mark_interrupted``：未处理流水挂起不丢（pending 保留）；
    - ``resume``：返回挂起流水补处理，并记录中断窗口说明——中断期间发生的
      事件**不追补**（系统不声称采到了中断窗口内的事）；
    - 凭据失效报「凭据无效」而非「无历史」（R8，照源产品 status 命令纪律）。
    """

    batch_id: str
    state: str = CollectState.NOT_COLLECTED.value
    interrupt_reason: str = ""
    _pending: List[Dict[str, Any]] = field(default_factory=list)
    _interruption_windows: List[Dict[str, str]] = field(default_factory=list)

    def hold(self, payload: Dict[str, Any]) -> None:
        """登记待处理流水（采集前挂起，中断不丢）。"""
        self._pending.append(payload)

    def mark_interrupted(self, reason: str, *, at: Optional[str] = None) -> None:
        if reason == "凭据无效" or "AUTH" in reason.upper() or "CREDENTIAL" in reason.upper():
            # R8：凭据失效报「凭据无效」，不得报成「无历史」
            self.interrupt_reason = "凭据无效"
        else:
            self.interrupt_reason = reason
        self.state = CollectState.INTERRUPTED.value
        self._interruption_windows.append({"start": at or _now(), "end": "", "reason": self.interrupt_reason})

    def resume(self, *, at: Optional[str] = None) -> Dict[str, Any]:
        """恢复：挂起流水补处理（不丢）；中断窗口关闭并标注不追补。"""
        held = list(self._pending)
        self._pending.clear()
        self.state = CollectState.COLLECTED.value if held else CollectState.NOT_COLLECTED.value
        if self._interruption_windows:
            window = self._interruption_windows[-1]
            if not window["end"]:
                window["end"] = at or _now()
                window["note"] = "中断期间发生的事件不追补（照源产品 resume 语义）"
        return {
            "batch_id": self.batch_id,
            "resumed_pending": len(held),
            "pending_payloads": held,
            "note": "挂起流水恢复后补处理；中断期间发生的事不追补",
        }

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def status_line(self) -> str:
        """状态灯三态文案（任务 51 接线用）：没采到 ≠ 没发生。"""
        if self.state == CollectState.INTERRUPTED.value:
            return f"采集中断（{self.interrupt_reason}）：挂起 {self.pending_count} 条待恢复补处理，中断期间的事不追补"
        if self.state == CollectState.COLLECTED.value:
            return f"已采到：本批采集完成，挂起 {self.pending_count} 条"
        return "尚未采集：本批次还没有采到数据（不代表没有故障发生）"