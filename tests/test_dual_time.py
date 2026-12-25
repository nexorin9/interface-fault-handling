"""任务 39：双时间分栏与三类提问测试。

断言组对齐 task.json id 39 的 steps：三类提问各自过滤正确、中文时间表达解析
正确、双时间倒挂样例按发生时间归类；另加显式区间回落、索引建成。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ifh.engine.dual_time import (
    PLANNED_FAULT_KIND,
    QUESTION_CURRENT,
    QUESTION_FUTURE,
    QUESTION_PAST,
    TimeWindow,
    filter_by_question,
    is_dual_time_inverted,
    is_planned_fact,
    parse_chinese_window,
    parse_window,
)
from ifh.storage.store import EvidenceStore

_CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=_CST)


def _fact(fact_id: str, event_time: str, ingest_time: str = "", **overrides: Any) -> Dict[str, Any]:
    base = {
        "fact_id": fact_id,
        "interface_code": "HIS-ORDER-SUBMIT",
        "normalized_error_code": "CONN_TIMEOUT",
        "event_time": event_time,
        "ingest_time": ingest_time or event_time,
        "error_text": "数据库连接超时",
        "summary": "",
        "fault_kind": "连接类",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------- 中文时间表达


def test_chinese_expressions_parse():
    """中文时间表达解析正确：近 7 天 / 今天 / 昨天 / 本周 / 上个月 / 今年。"""
    week = parse_chinese_window("近 7 天", now=NOW)
    assert week is not None and week.source == "chinese"
    assert week.label == "近 7 天"
    # 近 7 天含今天：start = now-6 天零点
    assert week.start == datetime(2026, 12, 18, 0, 0, tzinfo=_CST)
    assert week.contains(NOW)

    today = parse_chinese_window("今天", now=NOW)
    assert today.start == NOW.replace(hour=0, minute=0, second=0, microsecond=0)

    yesterday = parse_chinese_window("昨天", now=NOW)
    assert yesterday.start == (NOW - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    assert not yesterday.contains(NOW)

    last_month = parse_chinese_window("上个月", now=NOW)
    assert last_month is not None
    assert last_month.start == datetime(2026, 11, 1, 0, 0, tzinfo=_CST)
    assert last_month.end == datetime(2026, 11, 30, 23, 59, 59, tzinfo=_CST)
    assert last_month.contains(datetime(2026, 11, 15, 8, 0, tzinfo=_CST))
    assert not last_month.contains(NOW)

    this_year = parse_chinese_window("今年", now=NOW)
    assert this_year.start == datetime(2026, 1, 1, 0, 0, tzinfo=_CST)


def test_unparseable_expression_falls_back_to_explicit_range():
    """解析失败回落到显式区间，来源标注不静默猜。"""
    window = parse_window("前几天好像有过这么一档子事", start="2026-12-01T00:00:00+08:00",
                          end="2026-12-08T23:59:59+08:00", now=NOW)
    assert window.source == "fallback"
    assert window.start == datetime(2026, 12, 1, 0, 0, tzinfo=_CST)
    assert window.end == datetime(2026, 12, 8, 23, 59, 59, tzinfo=_CST)

    # 无任何输入 → 全时间窗（open）
    open_window = parse_window(None, now=NOW)
    assert open_window.source == "open"
    assert open_window.contains(NOW)

    # 显式区间文本（2026-12-01..2026-12-08）直接解析
    explicit = parse_window("2026-12-01..2026-12-08", now=NOW)
    assert explicit.source == "explicit"
    assert explicit.contains(datetime(2026, 12, 5, tzinfo=_CST))


# ---------------------------------------------------------------- 三类提问


def test_current_state_returns_latest_per_entity():
    """当前状态：同实体（接口码+标准化码）只取事件时间最新的一条。"""
    facts = [
        _fact("old", "2026-12-20T08:00:00+08:00"),
        _fact("new", "2026-12-23T08:00:00+08:00"),
        _fact("mid", "2026-12-21T08:00:00+08:00"),
        _fact("other-iface", "2026-12-24T08:00:00+08:00", interface_code="LIS-REPORT-QUERY"),
    ]
    result = filter_by_question(facts, QUESTION_CURRENT, now=NOW)
    ids = {f["fact_id"] for f in result}
    assert ids == {"new", "other-iface"}, "每个实体各取最新一条"


def test_past_events_filter_by_window():
    """过去事件：时间窗内（按事件时间）过滤，边界含等号。"""
    facts = [
        _fact("in-1", "2026-12-22T08:00:00+08:00"),
        _fact("in-2", "2026-12-24T12:00:00+08:00"),   # 边界：等于 end
        _fact("out", "2026-12-10T08:00:00+08:00"),
    ]
    window = TimeWindow(start=datetime(2026, 12, 22, 0, 0, tzinfo=_CST),
                        end=datetime(2026, 12, 24, 12, 0, 0, tzinfo=_CST),
                        source="explicit")
    result = filter_by_question(facts, QUESTION_PAST, window=window, now=NOW)
    ids = {f["fact_id"] for f in result}
    assert ids == {"in-1", "in-2"}, "窗内两条（含上边界），窗外剔除"


def test_future_plans_filter_planned_facts():
    """将来计划：计划类事实（fault_kind 或文案标记）且事件时间不早于当前。"""
    facts = [
        _fact("plan-kind", "2026-12-25T08:00:00+08:00", fault_kind=PLANNED_FAULT_KIND),
        _fact("plan-text", "2026-12-26T08:00:00+08:00",
              error_text="拟于下周检修结算接口", summary="计划维护"),
        _fact("past-fault", "2026-12-20T08:00:00+08:00"),
        _fact("plan-but-past", "2026-12-20T08:00:00+08:00", fault_kind=PLANNED_FAULT_KIND),
    ]
    assert is_planned_fact(facts[0]) and is_planned_fact(facts[1])
    assert not is_planned_fact(facts[2])
    result = filter_by_question(facts, QUESTION_FUTURE, now=NOW)
    ids = {f["fact_id"] for f in result}
    assert ids == {"plan-kind", "plan-text"}, "计划类且未到的才进将来计划；过去的计划不算"


def test_unknown_question_raises():
    """未知提问类型显式报错，不静默返回全量。"""
    with pytest.raises(ValueError):
        filter_by_question([_fact("f", "2026-12-20T08:00:00+08:00")], "未来的过去", now=NOW)


# ---------------------------------------------------------------- 双时间倒挂


def test_inverted_dual_time_still_classified_by_event_time():
    """双时间倒挂（事件时间晚于采集时间）仍按发生时间归类。"""
    # 倒挂事实：采集于 12-20，事件时间 12-23（时钟漂移/补录）
    inverted = _fact("inv", "2026-12-23T08:00:00+08:00", ingest_time="2026-12-20T08:00:00+08:00")
    assert is_dual_time_inverted(inverted) is True
    assert is_dual_time_inverted(_fact("normal", "2026-12-20T08:00:00+08:00",
                                       ingest_time="2026-12-20T09:00:00+08:00")) is False

    # 过去事件窗 12-22 ~ 12-24：倒挂事实按事件时间 12-23 进窗（若按采集时间 12-20 则窗外）
    window = TimeWindow(start=datetime(2026, 12, 22, 0, 0, tzinfo=_CST),
                        end=datetime(2026, 12, 24, 23, 59, tzinfo=_CST), source="explicit")
    result = filter_by_question([inverted], QUESTION_PAST, window=window, now=NOW)
    assert [f["fact_id"] for f in result] == ["inv"], "倒挂事实仍按发生时间归类"

    # 当前状态：倒挂事实事件时间最新 → 进当前状态
    current = filter_by_question(
        [inverted, _fact("older", "2026-12-21T08:00:00+08:00")], QUESTION_CURRENT, now=NOW,
    )
    assert {f["fact_id"] for f in current} == {"inv"}


# ---------------------------------------------------------------- 索引


def test_dual_time_indexes_built(tmp_path: Path):
    """双时间字段索引建成：event_time 与 ingest_time 都可查。"""
    store = EvidenceStore(tmp_path / "evidence.db")
    store.migrate()
    rows = store.connect().execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'fault_facts'",
    ).fetchall()
    names = {row["name"] for row in rows}
    assert "idx_facts_event_time" in names
    assert "idx_facts_ingest_time" in names
    store.close()