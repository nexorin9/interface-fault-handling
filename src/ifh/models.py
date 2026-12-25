"""故障事件、故障事实与处置依据卡的数据模型。

字段口径对齐 spec.md §2.1：三种取数形态（Oracle 只读视图 / 文件投递 / 正式接口）
产出**同一个** `FaultEvent` 结构；`source_ref` + `source_line` 是依据卡点回原始记录的依据（R1）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List


class FactState(str, Enum):
    """业务状态六态（spec.md §4）。

    状态只由人工确认推进：模型与程序都不得自动写回、自动推进状态。
    """

    COLLECTED = "采集"
    CLUSTERED = "归簇"
    PENDING_CONFIRM = "待确认"
    REGISTERED = "已登记(持回执号)"
    CLOSED = "已闭环"
    REUSED = "被复用"


class CollectState(str, Enum):
    """采集状态三态：没采到 ≠ 没发生。

    采集中断时界面禁止显示「首次出现 · 无先例」（R8）。
    """

    COLLECTED = "已采到"
    INTERRUPTED = "采集中断"
    NOT_COLLECTED = "尚未采集"


class ParseStatus(str, Enum):
    """单行解析状态。脏行标「不可解析」并计入失败计数，不静默丢弃。"""

    OK = "可解析"
    UNPARSEABLE = "不可解析"


class NormalizeStatus(str, Enum):
    """错误码标准化状态。未知厂商码保留原值，不猜语义。"""

    EXACT = "精确命中"
    DERIVED = "由文案派生"
    UNKNOWN_VENDOR = "未知厂商码"


@dataclass(frozen=True)
class FaultEvent:
    """一条接口错误事件（取数适配层的统一产物）。"""

    event_time: str
    ingest_time: str
    interface_code: str
    caller_system: str
    raw_error_code: str
    normalized_error_code: str
    error_text: str
    payload_digest: str
    payload_shape: str
    source_ref: str
    source_line: int
    batch_date: str = ""
    source_kind: str = "file_drop"
    parse_status: str = ParseStatus.OK.value
    normalize_status: str = NormalizeStatus.EXACT.value

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FaultFact:
    """一条只增不改的故障事实（事实层一行）。"""

    fact_id: str
    event_time: str
    ingest_time: str
    interface_code: str
    caller_system: str
    raw_error_code: str
    normalized_error_code: str
    error_text: str
    payload_digest: str
    payload_shape: str
    source_ref: str
    source_line: int
    batch_date: str = ""
    source_kind: str = "file_drop"
    parse_status: str = ParseStatus.OK.value
    normalize_status: str = NormalizeStatus.EXACT.value
    fault_kind: str = ""
    state: str = FactState.COLLECTED.value
    created_at: str = ""
    summary: str = ""
    handled_by: str = ""
    receipt_id: str = ""
    #: 是否可用于出依据卡。人工补录出处缺失 → False（仅内部检索可见，R1）。
    card_eligible: bool = True

    @classmethod
    def from_event(
        cls,
        fact_id: str,
        event: FaultEvent,
        *,
        fault_kind: str = "",
        created_at: str = "",
        summary: str = "",
    ) -> "FaultFact":
        return cls(
            fact_id=fact_id,
            event_time=event.event_time,
            ingest_time=event.ingest_time,
            interface_code=event.interface_code,
            caller_system=event.caller_system,
            raw_error_code=event.raw_error_code,
            normalized_error_code=event.normalized_error_code,
            error_text=event.error_text,
            payload_digest=event.payload_digest,
            payload_shape=event.payload_shape,
            source_ref=event.source_ref,
            source_line=event.source_line,
            batch_date=event.batch_date,
            source_kind=event.source_kind,
            parse_status=event.parse_status,
            normalize_status=event.normalize_status,
            fault_kind=fault_kind,
            state=FactState.COLLECTED.value,
            created_at=created_at,
            summary=summary,
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EvidenceConclusion:
    """依据卡里的一条结论。

    R1：缺 (source_ref, source_line) 的结论不得展示，已在组装阶段剔除并计数。

    ``note`` 承载失败路径标注（任务 42）：归属待裁定等显式降级信息。
    """

    fact_id: str
    conclusion: str
    handled_by: str
    occurred_at: str
    source_ref: str
    source_line: int
    confidence: float
    recurrence_count: int = 0
    receipt_id: str = ""
    note: str = ""


@dataclass(frozen=True)
class EvidenceCard:
    """处置依据卡：接口岗据此判断「上次这类错是怎么修的、出处在第几行、是否复发」。"""

    card_id: str
    interface_code: str
    normalized_error_code: str
    summary: str
    conclusions: List[EvidenceConclusion] = field(default_factory=list)
    recurrence_count: int = 0
    first_seen_at: str = ""
    last_seen_at: str = ""
    degraded: bool = False
    generated_at: str = ""
    unusable_conclusions: int = 0
    #: 出处失效问题清单（任务 42）：每条含 fact_id / failure_code / message，
    #: 查得到但点不回去时显式降级，不给无出处的结论。
    source_issues: List[Dict[str, Any]] = field(default_factory=list)
    #: 归属待裁定（任务 42）：命中归属歧义事实的卡片标此旗标，
    #: 该条不参与自动归簇，交人工裁定。
    attribution_pending: bool = False
    #: 需人工裁定（低置信/降级/出处失效/归属歧义任一情形）。
    needs_human: bool = False

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        return data


@dataclass(frozen=True)
class CollectFailure:
    """一条取数失败记录（脏行、缺列、乱码等），带稳定错误码，可观测可复核。"""

    error_code: str
    message: str
    source_ref: str
    source_line: int
    parse_status: str = ParseStatus.UNPARSEABLE.value
    preview: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
