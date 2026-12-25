"""双时间分栏与三类提问（事件时间 vs 采集时间）。

源产品主张时间感知但开源实现不支持，本项目补上双时间（spec.md §2.1：
``event_time`` 事件发生时间 / ``ingest_time`` 采集时间）：

- **三类提问**分别过滤：当前状态（同实体最新事实）/ 过去事件（时间窗内）/
  将来计划（计划类事实）——避免把「什么时候发现的」当成「什么时候发生的」；
- **分类一律按事件时间**：双时间倒挂（事件时间晚于采集时间，时钟漂移/补录
  常见）的事实仍按发生时间归类，采集时间只作数据质量提示；
- 时间窗解析支持「近 7 天」「上个月」等中文表达；解析失败回落到显式区间
  （start/end 参数），回落行为标注来源，不静默猜。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Mapping, Optional, Sequence, Tuple

_CST = timezone(timedelta(hours=8))

#: 三类提问。
QUESTION_CURRENT = "当前状态"
QUESTION_PAST = "过去事件"
QUESTION_FUTURE = "将来计划"
QUESTIONS: Tuple[str, ...] = (QUESTION_CURRENT, QUESTION_PAST, QUESTION_FUTURE)

#: 计划类事实的标记（fault_kind 或文案关键词）。
PLANNED_FAULT_KIND = "计划类"
_PLANNED_MARKERS = ("计划", "预排", "待执行", "拟于", " upcoming")

#: 中文时间表达：近 N 天 / 最近 N 天。
_RELATIVE_DAYS_RE = re.compile(r"(近|最近)\s*(\d+)\s*天")

# 显式区间：2026-12-01..2026-12-08 或 2026-12-01~2026-12-08
_EXPLICIT_RANGE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})\s*(?:\.\.|~|～|至|到)\s*(\d{4}-\d{2}-\d{2})",
)


@dataclass(frozen=True)
class TimeWindow:
    """解析后的时间窗（含来源标注：中文表达 / 显式区间 / 回落）。"""

    start: Optional[datetime]
    end: Optional[datetime]
    source: str = "explicit"
    label: str = ""

    def contains(self, moment: Optional[datetime]) -> bool:
        if moment is None:
            return False
        if self.start is not None and moment < self.start:
            return False
        if self.end is not None and moment > self.end:
            return False
        return True


def _parse_iso(value: str) -> Optional[datetime]:
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_CST)
    return parsed


def parse_chinese_window(text: str, *, now: Optional[datetime] = None) -> Optional[TimeWindow]:
    """中文时间表达解析：近 N 天 / 今天 / 昨天 / 本周 / 上周 / 本月 / 上个月 / 今年。

    解析不了返回 None（由调用方回落显式区间），不静默猜。
    """
    reference = now or datetime.now(_CST)
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    match = _RELATIVE_DAYS_RE.search(cleaned)
    if match:
        days = int(match.group(2))
        start = (reference - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = reference.replace(hour=23, minute=59, second=59, microsecond=0)
        return TimeWindow(start=start, end=end, source="chinese", label=f"近 {days} 天")

    if "今天" in cleaned:
        start = reference.replace(hour=0, minute=0, second=0, microsecond=0)
        return TimeWindow(start=start, end=reference.replace(hour=23, minute=59, second=59),
                          source="chinese", label="今天")
    if "昨天" in cleaned:
        day = reference - timedelta(days=1)
        start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        return TimeWindow(start=start, end=day.replace(hour=23, minute=59, second=59),
                          source="chinese", label="昨天")
    if "本周" in cleaned or "这周" in cleaned:
        start = (reference - timedelta(days=reference.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0)
        return TimeWindow(start=start, end=reference.replace(hour=23, minute=59, second=59),
                          source="chinese", label="本周")
    if "上周" in cleaned:
        this_monday = reference - timedelta(days=reference.weekday())
        start = (this_monday - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = (this_monday - timedelta(seconds=1))
        return TimeWindow(start=start, end=end, source="chinese", label="上周")
    if "本月" in cleaned:
        start = reference.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return TimeWindow(start=start, end=reference.replace(hour=23, minute=59, second=59),
                          source="chinese", label="本月")
    if "上个月" in cleaned or "上月" in cleaned:
        this_month = reference.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = this_month - timedelta(seconds=1)
        start = (end.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
        return TimeWindow(start=start, end=end, source="chinese", label="上个月")
    if "今年" in cleaned:
        start = reference.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        return TimeWindow(start=start, end=reference.replace(hour=23, minute=59, second=59),
                          source="chinese", label="今年")
    return None


def parse_window(
    text: Optional[str] = None,
    *,
    start: Optional[str] = None,
    end: Optional[str] = None,
    now: Optional[datetime] = None,
) -> TimeWindow:
    """时间窗解析入口：中文表达优先；解析失败回落显式区间；都不给 → 全时间窗。

    回落来源标注在 ``TimeWindow.source``（chinese / explicit / fallback / open），
    界面与产物据此提示「按显式区间检索」，不静默猜。
    """
    if text:
        chinese = parse_chinese_window(text, now=now)
        if chinese is not None:
            return chinese
        explicit = _EXPLICIT_RANGE_RE.search(text)
        if explicit:
            start_value = _parse_iso(f"{explicit.group(1)}T00:00:00+08:00")
            end_value = _parse_iso(f"{explicit.group(2)}T23:59:59+08:00")
            if start_value and end_value:
                return TimeWindow(start=start_value, end=end_value, source="explicit",
                                  label=f"{explicit.group(1)} 至 {explicit.group(2)}")
        # 解析失败：回落显式区间参数
        if start or end:
            return TimeWindow(start=_parse_iso(start or ""), end=_parse_iso(end or ""),
                              source="fallback", label=f"显式区间回落：{start or ''} ~ {end or ''}")
        return TimeWindow(start=None, end=None, source="fallback",
                          label="时间表达解析失败，回落为全时间窗（请给显式区间）")
    if start or end:
        return TimeWindow(start=_parse_iso(start or ""), end=_parse_iso(end or ""),
                          source="explicit", label=f"{start or ''} ~ {end or ''}")
    return TimeWindow(start=None, end=None, source="open", label="全时间窗")


def is_planned_fact(fact: Mapping[str, object]) -> bool:
    """计划类事实判定：fault_kind=计划类 或 文案含计划标记。"""
    if str(fact.get("fault_kind") or "") == PLANNED_FAULT_KIND:
        return True
    text = f"{fact.get('error_text', '')} {fact.get('summary', '')}"
    return any(marker in text for marker in _PLANNED_MARKERS)


def is_dual_time_inverted(fact: Mapping[str, object]) -> bool:
    """双时间倒挂：事件时间晚于采集时间（时钟漂移/补录的现场信号）。"""
    event_time = _parse_iso(str(fact.get("event_time") or ""))
    ingest_time = _parse_iso(str(fact.get("ingest_time") or ""))
    if event_time is None or ingest_time is None:
        return False
    return event_time > ingest_time


def group_latest_by_entity(facts: Sequence[Mapping[str, object]]) -> List[Mapping[str, object]]:
    """同实体（接口码+标准化码）取事件时间最新的一条（「当前状态」用）。"""
    latest: dict = {}
    for fact in facts:
        key = f"{fact.get('interface_code', '')}|{fact.get('normalized_error_code', '')}"
        moment = _parse_iso(str(fact.get("event_time") or "")) or datetime.min.replace(tzinfo=_CST)
        current = latest.get(key)
        if current is None or moment > current[0]:
            latest[key] = (moment, fact)
    return [pair[1] for pair in latest.values()]


def filter_by_question(
    facts: Sequence[Mapping[str, object]],
    question: str,
    *,
    window: Optional[TimeWindow] = None,
    now: Optional[datetime] = None,
) -> List[Mapping[str, object]]:
    """三类提问过滤。分类一律按**事件时间**（双时间倒挂仍按发生时间归类）。"""
    if question == QUESTION_CURRENT:
        return group_latest_by_entity(facts)

    if question == QUESTION_PAST:
        resolved = window or parse_window(None, now=now)
        result: List[Mapping[str, object]] = []
        for fact in facts:
            moment = _parse_iso(str(fact.get("event_time") or ""))
            if resolved.contains(moment):
                result.append(fact)
        return result

    if question == QUESTION_FUTURE:
        reference = now or datetime.now(_CST)
        planned = [fact for fact in facts if is_planned_fact(fact)]
        if window is not None:
            planned = [
                fact for fact in planned
                if window.contains(_parse_iso(str(fact.get("event_time") or "")))
            ]
        else:
            # 将来计划：计划类且事件时间（发生/预排时间）不早于当前
            planned = [
                fact for fact in planned
                if (_parse_iso(str(fact.get("event_time") or "")) or reference) >= reference
            ]
        return planned

    raise ValueError(f"未知提问类型：{question!r}（词表：{'/'.join(QUESTIONS)}）")