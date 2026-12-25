"""取数适配层统一契约（spec.md §2.1 / §6.3）。

三种真实取数形态（Oracle 只读视图 / 文件投递 / 正式接口与前置机）
以及人工补录，产出**同一个** `FaultEvent` 内部结构：

- 字段口径以 `FAULT_EVENT_FIELDS` 为准，与 spec.md §2.1 逐字段对齐；
- 必填字段缺失 → 显式报错（`AdapterError` 带稳定错误码），**不静默补默认值**；
- 脏行进 `failures` 清单并计入运行摘要，不丢弃、不改动其它行；
- 每条事件必须带 `source_ref` + `source_line`，供依据卡点回原始记录（R1）。

conformance（任务 20）与失败路径矩阵（任务 21）都建立在本契约上。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ifh.models import CollectFailure, FaultEvent


class AdapterError(RuntimeError):
    """取数失败：带稳定错误码与可读说明（失败要硬失败并写明理由）。

    错误码命名约定（任务 53 的错误码表会收编为六类可观测口径）：

    - ``SOURCE_*``   —— 来源不存在 / 为空 / 半截文件
    - ``COLUMN_*``   —— 表头或视图列缺失、改名
    - ``ROW_*``      —— 单行级脏数据（不整批报废）
    - ``AUTH_*``     —— 凭据缺失 / 无效 / 无权限
    - ``TIMEOUT``    —— 连接或读取超时
    - ``VENDOR_*``   —— 厂商回执码（含未收录码保留原值）
    """

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message

    def to_dict(self) -> Dict[str, str]:
        return {"error_code": self.error_code, "message": self.message}


#: FaultEvent 字段规范（与 spec.md §2.1 逐字段对齐）。
#: (字段名, 类型, 是否必填, 说明)。必填字段为空 → validate_event 显式报错。
FAULT_EVENT_FIELDS: Tuple[Tuple[str, type, bool, str], ...] = (
    ("event_time", str, True, "事件发生时间，ISO8601 带时区（非采集时间）"),
    ("ingest_time", str, True, "采集时间，ISO8601 带时区，与 event_time 构成双时间"),
    ("interface_code", str, True, "本院接口目录中的接口码；归属歧义时置空并标 ambiguous"),
    ("caller_system", str, False, "调用方系统名"),
    ("raw_error_code", str, False, "厂商原始错误码，可为空；始终留存原值不被覆盖"),
    ("normalized_error_code", str, False, "标准化错误码；缺码时由 error_text 派生"),
    ("error_text", str, True, "原始错误文案（中文长句 / 堆栈片段 / HTML 错误页三形态）"),
    ("payload_digest", str, True, "请求报文 SHA-256 前 16 位；不落报文原文"),
    ("payload_shape", str, False, "报文形状（字段名列表，不含取值）"),
    ("source_ref", str, True, "来源定位（视图名 / 文件名 / 接口路径）"),
    ("source_line", int, True, "来源行号，供依据卡点回原始记录"),
)

REQUIRED_EVENT_FIELDS: Tuple[str, ...] = tuple(
    name for name, _typ, required, _note in FAULT_EVENT_FIELDS if required
)


def validate_event(event: FaultEvent) -> None:
    """校验一条事件的必填字段；缺失即显式报错，不静默补默认值。"""
    missing: List[str] = []
    for name in REQUIRED_EVENT_FIELDS:
        value = getattr(event, name, None)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(name)
    if missing:
        raise AdapterError(
            "EVENT_FIELD_MISSING",
            f"事件缺少必填字段：{'、'.join(missing)}（source_ref={event.source_ref} "
            f"source_line={event.source_line}），不静默补默认值",
        )


@dataclass
class CollectResult:
    """一次取数的完整结果：事件 + 失败清单 + 运行摘要计数。

    失败路径矩阵（任务 21）要求：每条失败带稳定错误码、写入运行摘要计数，
    且不产生半条脏数据入库。
    """

    source_ref: str
    source_kind: str
    events: List[FaultEvent] = field(default_factory=list)
    failures: List[CollectFailure] = field(default_factory=list)
    total_rows: int = 0
    duplicate_rows: int = 0
    skipped_rows: int = 0
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def failure_count(self) -> int:
        return len(self.failures)

    def summary(self) -> Dict[str, Any]:
        """运行摘要：成功 / 失败 / 去重 / 跳过四个计数都要出现，不报喜不报忧。"""
        return {
            "source_ref": self.source_ref,
            "source_kind": self.source_kind,
            "total_rows": self.total_rows,
            "collected": len(self.events),
            "failures": self.failure_count,
            "duplicate_rows": self.duplicate_rows,
            "skipped_rows": self.skipped_rows,
        }


class SourceAdapter(ABC):
    """取数适配层统一接口。

    子类只需把各自形态的原始数据（视图行 / CSV·xlsx / 接口 JSON）
    归一成 `FaultEvent`；字段口径、失败语义、摘要计数由本基类约定。
    """

    #: 来源类型标识（写进 FaultEvent.source_kind，检索可按来源过滤）。
    source_kind: str = "unknown"

    @abstractmethod
    def collect_detail(self) -> CollectResult:
        """取数并返回完整结果（事件 + 失败清单 + 计数）。"""

    def collect(self) -> List[FaultEvent]:
        """统一契约入口：产出 `List[FaultEvent]`（三种形态同一内部结构）。"""
        result = self.collect_detail()
        for event in result.events:
            validate_event(event)
        return result.events

    def describe(self) -> Dict[str, Any]:
        """适配层自检信息（凭据位是否齐备等），供 doctor 命令使用。"""
        return {"source_kind": self.source_kind}


def failure_for(
    error_code: str,
    message: str,
    source_ref: str,
    source_line: int,
    preview: str = "",
) -> CollectFailure:
    """构造一条带稳定错误码的失败记录（不丢弃、可复核）。"""
    return CollectFailure(
        error_code=error_code,
        message=message,
        source_ref=source_ref,
        source_line=source_line,
        preview=preview,
    )


def events_equal(left: FaultEvent, right: FaultEvent, compare_fields: Sequence[str]) -> List[str]:
    """conformance 比对工具：返回不一致的字段名清单（空 = 逐字段相等）。

    比对失败时调用方应打印首个不一致字段的两侧取值，便于当场定位口径差异。
    """
    diffs: List[str] = []
    for name in compare_fields:
        if getattr(left, name, None) != getattr(right, name, None):
            diffs.append(name)
    return diffs