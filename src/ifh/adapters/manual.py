"""人工补录 adapter：处置结论与出处（工单号 / 群消息编号 / 厂商邮件）。

现场：处置结论常只存在于群消息与邮件里。厂商工程师补录后成为一条
**带出处的处置事实**，与自动采集的事实写同一张事实表（source_kind=manual），
供下次检索命中；出处缺失的补录标「不可用于出卡」，仅内部检索可见（R1）。

硬纪律：

- 处置人**只落工号占位不落姓名**（含中文一律拒收，进失败清单）；
- 结论正文入库前统一过脱敏（身份证 / 住院号 / 手机号 / 银行卡，见 ``ifh.redaction``）；
- 出处类型固定三选一：工单号 / 群消息编号 / 厂商邮件；出处编号必填。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Sequence, Tuple

from ifh.adapters.base import CollectResult, SourceAdapter, failure_for
from ifh.models import CollectFailure, FaultEvent, FaultFact, ParseStatus
from ifh.redaction import is_valid_staff_id, redact_text

_CST = timezone(timedelta(hours=8))

#: 出处类型（固定枚举）。
SOURCE_TYPE_TICKET = "工单号"
SOURCE_TYPE_GROUP = "群消息编号"
SOURCE_TYPE_EMAIL = "厂商邮件"
SOURCE_TYPES: Tuple[str, ...] = (SOURCE_TYPE_TICKET, SOURCE_TYPE_GROUP, SOURCE_TYPE_EMAIL)


@dataclass(frozen=True)
class ManualRecord:
    """一条人工补录输入（厂商工程师 / 接口岗填写）。"""

    conclusion: str
    """处置结论正文（入库前过脱敏）。"""

    source_type: str = ""
    """出处类型：工单号 / 群消息编号 / 厂商邮件。"""

    source_id: str = ""
    """出处编号：工单号本身 / 群消息编号 / 邮件主题标识。"""

    handled_by: str = ""
    """处置人工号（占位，不落姓名）。"""

    occurred_at: str = ""
    """处置发生时间（ISO8601 带时区）。"""

    interface_code: str = ""
    raw_error_code: str = ""
    error_text: str = ""
    payload_digest: str = ""
    batch_date: str = ""


def _fact_id(record: ManualRecord, redacted_conclusion: str) -> str:
    seed = f"manual|{record.source_type}|{record.source_id}|{redacted_conclusion}|{record.occurred_at}"
    return "fact-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


class ManualAdapter(SourceAdapter):
    """人工补录 adapter：把补录记录转成带出处（或标不可出卡）的处置事实。

    与三种取数 adapter 的差别：补录不产生采集事件（``collect()`` 为空列表），
    产物是 ``collect_facts()`` 的处置事实；失败语义走 ``collect_detail()`` 的
    failures 清单（出处缺失不拒收，但标 card_eligible=False）。
    """

    source_kind = "manual"

    def __init__(self, records: Sequence[ManualRecord]) -> None:
        self.records = list(records)

    # -- 契约实现 ---------------------------------------------------------

    def collect(self) -> List[FaultEvent]:
        """人工补录不产生采集事件；统一契约下返回空列表。"""
        return []

    def collect_detail(self) -> CollectResult:
        result = CollectResult(source_ref="manual", source_kind=self.source_kind)
        facts, failures = self.collect_facts()
        result.events = []
        result.failures = list(failures)
        result.extra["facts"] = facts
        result.extra["collect_state"] = "已采到" if facts else "尚未采集"
        return result

    def collect_facts(self) -> Tuple[List[FaultFact], List[CollectFailure]]:
        """把补录记录转成处置事实；返回 (事实, 失败清单)。"""
        facts: List[FaultFact] = []
        failures: List[CollectFailure] = []
        ingest_ts = datetime.now(_CST).isoformat()

        for index, record in enumerate(self.records, start=1):
            conclusion = (record.conclusion or "").strip()
            if not conclusion:
                failures.append(
                    failure_for(
                        "MANUAL_CONCLUSION_EMPTY",
                        f"第 {index} 条补录缺处置结论正文，不入库",
                        "manual",
                        index,
                    )
                )
                continue

            if not is_valid_staff_id(record.handled_by):
                failures.append(
                    failure_for(
                        "MANUAL_HANDLED_BY_INVALID",
                        f"第 {index} 条补录的处置人不是有效工号占位"
                        "（只落工号不落姓名，含中文或空值拒收；原值不落日志）",
                        "manual",
                        index,
                    )
                )
                continue

            redacted = redact_text(conclusion)
            source_ok = record.source_type in SOURCE_TYPES and bool(record.source_id.strip())
            if source_ok:
                source_ref = f"{record.source_type}:{record.source_id.strip()}"
            else:
                # 出处缺失：不拒收，但标「不可用于出卡」，仅内部检索可见
                source_ref = ""
                failures.append(
                    failure_for(
                        "MANUAL_SOURCE_MISSING",
                        f"第 {index} 条补录缺出处（类型须为 {'/'.join(SOURCE_TYPES)} 之一且编号非空），"
                        "标为不可用于出卡，仅内部检索可见",
                        "manual",
                        index,
                    )
                )

            occurred_at = record.occurred_at.strip() or ingest_ts
            fact = FaultFact(
                fact_id=_fact_id(record, redacted),
                event_time=occurred_at,
                ingest_time=ingest_ts,
                interface_code=record.interface_code.strip(),
                caller_system="",
                raw_error_code=record.raw_error_code.strip(),
                normalized_error_code="",
                error_text=redacted,
                payload_digest=record.payload_digest.strip(),
                payload_shape="",
                source_ref=source_ref,
                source_line=0,  # 人工补录以出处编号定位，行号不适用
                batch_date=record.batch_date.strip() or occurred_at[:10],
                source_kind="manual",
                parse_status=ParseStatus.OK.value,
                normalize_status="",
                fault_kind="",
                state="采集",
                created_at=ingest_ts,
                summary=redacted,
                handled_by=record.handled_by.strip(),
                card_eligible=source_ok,
            )
            facts.append(fact)

        return facts, failures

    def describe(self):
        return {
            "source_kind": self.source_kind,
            "records": len(self.records),
            "source_types": list(SOURCE_TYPES),
        }