"""任务 22：抽取输出 schema 与结构化解析测试。

五类断言对齐 task.json id 22 的 steps：合法输出、缺必填字段、类型错误、
confidence 越界、evidence_span 定位不到；另加「缺字段填 null 不编造」。
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest

from ifh.engine.extract import parse_extraction, validate_payload, converge_fact
from ifh.gateway.model import FACTS_SCHEMA

EVENTS: List[Dict[str, Any]] = [
    {
        "event_time": "2026-12-10T08:00:01+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "error_text": "调用订单提交接口时数据库连接超时，等待 30 秒后仍未获得连接",
    },
    {
        "event_time": "2026-12-10T09:00:00+08:00",
        "interface_code": "LIS-REPORT-QUERY",
        "error_text": "报告回传校验失败：缺少必填字段 reportType",
    },
]


def _valid_payload() -> Dict[str, Any]:
    return {
        "facts": [
            {
                "interface_code": "HIS-ORDER-SUBMIT",
                "normalized_error_code": "CONN_TIMEOUT",
                "root_cause": "中间件与 HIS 库之间网络链路不通",
                "summary": "订单提交接口连接超时，建议核对防火墙白名单",
                "evidence_span": {"start": 0, "end": 18},
                "confidence": 0.86,
            },
        ],
    }


def test_valid_output_parsed_and_span_locatable():
    """合法输出：schema 通过、span 在原文定位到、事实可用。"""
    outcome = parse_extraction(_valid_payload(), events=EVENTS)
    assert outcome.schema_valid
    assert outcome.summary()["usable"] == 1
    fact = outcome.facts[0]
    assert fact.usable
    assert fact.evidence_span == (0, 18)
    # span 回指的内容确实是原文片段（在源事件文本的字符范围内）
    source_text = EVENTS[fact.source_event_index]["error_text"]
    assert 0 <= fact.evidence_span[0] < fact.evidence_span[1] <= len(source_text)
    assert source_text.startswith("调用订单提交接口时数据库连接超时")
    assert fact.confidence == 0.86
    assert fact.source_event_index == 0


def test_missing_required_field_rejected():
    """缺必填字段：schema 校验失败，不编造、不当成事实入库。"""
    payload = _valid_payload()
    del payload["facts"][0]["root_cause"]
    facts, error = validate_payload(payload)
    assert facts == []
    assert "root_cause" in error
    outcome = parse_extraction(payload, events=EVENTS)
    assert not outcome.schema_valid
    assert outcome.facts == []
    assert "schema 校验失败" in outcome.schema_error


def test_type_error_rejected():
    """类型错误（confidence 给字符串 / span 给字符串）：schema 拦截。"""
    payload = _valid_payload()
    payload["facts"][0]["confidence"] = "high"
    _, error = validate_payload(payload)
    assert error, "字符串 confidence 应被 schema 拦截"

    payload2 = _valid_payload()
    payload2["facts"][0]["evidence_span"] = "0-18"
    _, error2 = validate_payload(payload2)
    assert error2


def test_confidence_out_of_range_converged():
    """confidence 越界：解析层收敛到 0–1（截断，不整条丢弃）。"""
    payload = _valid_payload()
    payload["facts"][0]["confidence"] = 1.7
    outcome = parse_extraction(payload, events=EVENTS)
    assert outcome.schema_valid  # schema 只约束类型，值域由解析层收敛
    assert outcome.facts[0].confidence == 1.0
    assert outcome.facts[0].usable

    payload["facts"][0]["confidence"] = -0.3
    outcome2 = parse_extraction(payload, events=EVENTS)
    assert outcome2.facts[0].confidence == 0.0

    # 直接走收敛函数（绕过 schema 的脏数据同样收敛）
    fact = converge_fact({"interface_code": "HIS-ORDER-SUBMIT",
                          "evidence_span": {"start": 0, "end": 5},
                          "confidence": "0.9"}, events=EVENTS)
    assert fact.confidence is None  # 非数字填 null，不编造


def test_unlocatable_span_marks_fact_unusable():
    """evidence_span 定位不到：该条判不可用并给原因，不照单收下。"""
    payload = _valid_payload()
    payload["facts"][0]["evidence_span"] = {"start": 5, "end": 999}  # 越界
    outcome = parse_extraction(payload, events=EVENTS)
    assert outcome.schema_valid
    assert outcome.unusable_count == 1
    fact = outcome.facts[0]
    assert not fact.usable
    assert "定位不到" in fact.unusable_reason
    assert outcome.usable_facts == []

    # 接口码匹配不到源事件 → 同样不可用
    payload["facts"][0]["interface_code"] = "NOT-EXIST-IFACE"
    payload["facts"][0]["evidence_span"] = {"start": 0, "end": 5}
    outcome2 = parse_extraction(payload, events=EVENTS)
    assert outcome2.unusable_count == 1
    assert "未匹配到任何源事件" in outcome2.facts[0].unusable_reason


def test_missing_fields_become_null_not_fabricated():
    """缺字段填 null 不编造：模型没给的 info 一律留空。"""
    payload = {
        "facts": [
            {
                "interface_code": "LIS-REPORT-QUERY",
                "normalized_error_code": "",
                "root_cause": "",
                "summary": "",
                "evidence_span": {"start": 0, "end": 10},
                "confidence": 0.5,
            },
        ],
    }
    outcome = parse_extraction(payload, events=EVENTS)
    fact = outcome.facts[0]
    assert fact.usable  # span 可定位
    assert fact.normalized_error_code is None  # 空串 → null，不编造
    assert fact.root_cause is None
    assert fact.summary is None


def test_schema_is_strict_on_unknown_fields():
    """强约束：多给字段（additionalProperties=false）也被 schema 拦截。"""
    payload = _valid_payload()
    payload["facts"][0]["extra_field"] = "x"
    _, error = validate_payload(payload)
    assert error
    assert FACTS_SCHEMA["properties"]["facts"]["items"]["additionalProperties"] is False