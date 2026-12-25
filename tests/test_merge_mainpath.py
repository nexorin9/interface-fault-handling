"""任务 9：单遍抽取与跨措辞根因归并主路径测试（核心 M3）。

断言组对齐 task.json id 9 的 steps：四类同义文案归入同一候选簇、候选簇输出
结构齐全、候选簇仅进待确认态且带依据引用、模型不可达时词法基线仍出簇、
模型增强归并生效、R5 待确认清单与硬规则分开、永不自动写回。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ifh.engine.pipeline import (
    R5_PENDING_NOTE,
    STATE_PENDING_CONFIRM,
    MergePipelineResult,
    run_merge_pipeline,
)
from ifh.gateway.model import GatewayConfig, ModelGateway

PROJECT_ROOT = Path(__file__).resolve().parent.parent

FOUR_PHRASING_EVENTS = [
    {
        "event_time": "2026-12-17T08:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "caller_system": "HIS",
        "raw_error_code": "ORA-12154",
        "error_text": "调用订单提交接口时数据库连接超时，等待 30 秒后仍未获得连接",
        "payload": '{"order_type":"OUTPATIENT"}',
        "source_ref": "drop_normal_8rows.csv",
        "source_line": 2,
    },
    {
        "event_time": "2026-12-17T09:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "caller_system": "HIS",
        "raw_error_code": "ORA-12535",
        "error_text": "中间件日志提示 TNS-12535 握手失败，订单提交连不上",
        "payload": '{"order_type":"INPATIENT"}',
        "source_ref": "drop_normal_8rows.csv",
        "source_line": 3,
    },
    {
        "event_time": "2026-12-17T10:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "caller_system": "HIS",
        "raw_error_code": "",
        "error_text": "获取连接等待超时，连接池耗尽，无空闲连接",
        "payload": '{"order_type":"OUTPATIENT"}',
        "source_ref": "drop_normal_8rows.csv",
        "source_line": 4,
    },
    {
        "event_time": "2026-12-17T11:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "caller_system": "HIS",
        "raw_error_code": "",
        "error_text": "事务锁等待超时，回滚后重试",
        "payload": '{"order_type":"EMR"}',
        "source_ref": "drop_normal_8rows.csv",
        "source_line": 5,
    },
]


def test_four_phrasings_merge_into_one_candidate_cluster():
    """跨措辞归并：「连接超时/ORA-12154/连接池耗尽/锁等待超时」归入同一候选簇。"""
    result = run_merge_pipeline(FOUR_PHRASING_EVENTS)  # 无模型：词法基线路径
    multi = [c for c in result.clusters if len(c.member_fact_refs) > 1]
    assert len(multi) == 1, f"四条同根因文案应归一簇：{[c.to_dict() for c in result.clusters]}"
    cluster = multi[0]
    assert sorted(cluster.member_fact_refs) == ["evt-1", "evt-2", "evt-3", "evt-4"]
    assert result.model_used is False
    assert result.degraded is True


def test_candidate_cluster_structure_complete():
    """候选簇输出结构：簇 id / 代表文案 / 根因描述 / 成员列表 / 置信度 / 依据引用。"""
    result = run_merge_pipeline(FOUR_PHRASING_EVENTS)
    cluster = next(c for c in result.clusters if len(c.member_fact_refs) > 1)
    assert cluster.cluster_id
    assert cluster.representative_text
    assert cluster.root_cause_draft  # 草稿：人工可改，不自动签名
    assert "人工可改" in cluster.root_cause_draft
    assert 0.0 <= cluster.confidence <= 1.0
    assert cluster.confidence_breakdown  # 构成可解释（lexical/model/entity/digest）
    assert cluster.merge_basis
    assert len(cluster.evidence_refs) == 4


def test_evidence_refs_point_back_to_source_records():
    """依据引用：每条都带 (source_ref, source_line)，点回输入事件（R1）。"""
    result = run_merge_pipeline(FOUR_PHRASING_EVENTS)
    cluster = next(c for c in result.clusters if len(c.member_fact_refs) > 1)
    by_ref = {e.fact_ref: e for e in cluster.evidence_refs}
    for index, event in enumerate(FOUR_PHRASING_EVENTS, start=1):
        ref = by_ref[f"evt-{index}"]
        assert ref.source_ref == event["source_ref"]
        assert ref.source_line == event["source_line"]
        assert ref.fact_ref in cluster.member_fact_refs


def test_clusters_only_enter_pending_confirm_state():
    """候选簇只进「待确认」：状态写死，模型不可达时降级标注正确。"""
    result = run_merge_pipeline(FOUR_PHRASING_EVENTS)
    assert result.clusters
    for cluster in result.clusters:
        assert cluster.state == STATE_PENDING_CONFIRM
        assert cluster.model_used is False
    assert result.summary()["states"] == [STATE_PENDING_CONFIRM]
    # 多成员簇须人工确认（R5 经验推断 + 降级路径）
    for cluster in result.clusters:
        if len(cluster.member_fact_refs) > 1:
            assert cluster.needs_human is True


def test_pipeline_never_writes_back():
    """永不自动写回：主路径模块不依赖任何写回组件，簇上无回执字段。"""
    source = (PROJECT_ROOT / "src" / "ifh" / "engine" / "pipeline.py").read_text(encoding="utf-8")
    assert "writeback" not in source.lower()
    assert "itsm" not in source.lower()
    result = run_merge_pipeline(FOUR_PHRASING_EVENTS)
    for cluster in result.clusters:
        assert not hasattr(cluster, "receipt_id")


def test_model_unavailable_lexical_baseline_still_produces_clusters():
    """模型不可达：词法基线仍出候选簇，degraded/model_used 标注正确。"""
    # gateway=None 即「未配置/不可达」的确定性路径
    result = run_merge_pipeline(FOUR_PHRASING_EVENTS, gateway=None)
    assert result.clusters, "模型不可达时候选簇不能为空"
    assert result.degraded is True
    assert result.model_used is False

    # 真网关 + 不可达替身：降级同样出簇
    from test_gateway_protocol import FakeSession

    session = FakeSession([TimeoutError("connection timed out")])
    gateway = ModelGateway(
        GatewayConfig(base_url="https://maas.internal/v1", api_key="K", model="m"),
        session=session, sleep=lambda _s: None,
    )
    result2 = run_merge_pipeline(FOUR_PHRASING_EVENTS, gateway=gateway)
    assert result2.clusters
    assert result2.degraded is True
    assert result2.model_used is False
    assert result2.model_error_code == "MODEL_TIMEOUT"


def test_model_enhanced_merge_joins_cross_family_clusters():
    """模型增强归并：词法不同族（鉴权 vs 连接超时、不同接口）的同根因事件
    经模型 root_cause 并入同簇——这类文案不共享关键词也不共享错误码，
    规则与 BM25 都做不到，正是模型相对规则不可替代之处。"""
    events = [
        {
            "event_time": "2026-12-17T12:00:00+08:00",
            "interface_code": "HIS-ORDER-SUBMIT",
            "raw_error_code": "ORA-01017",
            "error_text": "接口认证失败：用户名/口令无效",
            "payload": '{"order_type":"OUTPATIENT"}',
            "source_ref": "drop.csv",
            "source_line": 2,
        },
        {
            "event_time": "2026-12-17T12:30:00+08:00",
            "interface_code": "LIS-REPORT-QUERY",
            "raw_error_code": "ORA-12154",
            "error_text": "报告查询数据库连接超时",
            "payload": '{"report_type":"LAB"}',
            "source_ref": "drop.csv",
            "source_line": 3,
        },
    ]
    model_facts = {
        "facts": [
            {
                "interface_code": "HIS-ORDER-SUBMIT",
                "normalized_error_code": "INVALID_CREDENTIAL",
                "root_cause": "核心交换机电源波动，鉴权与连接服务同时受影响",
                "summary": "鉴权失败与连接超时同源于机房供电",
                "evidence_span": {"start": 0, "end": 6},
                "confidence": 0.9,
            },
            {
                "interface_code": "LIS-REPORT-QUERY",
                "normalized_error_code": "CONN_TIMEOUT",
                "root_cause": "核心交换机电源波动，鉴权与连接服务同时受影响",
                "summary": "连接超时同源于机房供电",
                "evidence_span": {"start": 0, "end": 6},
                "confidence": 0.85,
            },
        ],
    }
    from test_gateway_protocol import FakeSession, _chat_response

    session = FakeSession([_chat_response(json.dumps(model_facts, ensure_ascii=False))])
    gateway = ModelGateway(
        GatewayConfig(base_url="https://maas.internal/v1", api_key="K", model="m"),
        session=session,
    )
    result = run_merge_pipeline(events, gateway=gateway)
    assert result.model_used is True
    assert result.degraded is False
    merged = [c for c in result.clusters if len(c.member_fact_refs) > 1]
    assert len(merged) == 1, "同根因的跨接口事件应经模型归并为一簇"
    assert sorted(merged[0].member_fact_refs) == ["evt-1", "evt-2"]
    assert "模型根因分组" in merged[0].merge_basis
    assert "电源波动" in merged[0].root_cause_draft
    # 依据引用仍各自点回原始记录
    refs = {e.fact_ref: e for e in merged[0].evidence_refs}
    assert refs["evt-1"].source_line == 2 and refs["evt-2"].source_line == 3
    # 词法基线单独跑时这两条不同簇（证明归并是模型带来的增量）
    lexical_only = run_merge_pipeline(events, gateway=None)
    assert len(lexical_only.clusters) == 2


def test_r5_pending_list_separate_from_hard_rules():
    """R5 待确认清单：跨措辞归并候选全部入列，标经验推断，与硬规则分开。"""
    result = run_merge_pipeline(FOUR_PHRASING_EVENTS)
    assert len(result.r5_pending) == 1
    item = result.r5_pending[0]
    assert "经验推断" in item.note
    assert "R1–R4 / R6 / R8" in item.note
    assert item.note == R5_PENDING_NOTE
    assert sorted(item.member_fact_refs) == ["evt-1", "evt-2", "evt-3", "evt-4"]
    # 单条簇不进 R5 清单（没有归并行为）
    single = run_merge_pipeline([FOUR_PHRASING_EVENTS[0]])
    assert single.r5_pending == []


def test_undecodable_text_goes_to_failures_without_blocking():
    """脏文案进 failures 清单，不阻断其余事件（与取数层同口径）。"""
    events = list(FOUR_PHRASING_EVENTS)
    events.append({
        "event_time": "2026-12-17T13:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "raw_error_code": "",
        "error_text": b"\xff\xfe\x89\x20 garbage",
        "payload": "",
        "source_ref": "drop.csv",
        "source_line": 99,
    })
    result = run_merge_pipeline(events)
    assert len(result.failures) == 1
    assert result.failures[0]["error_code"] == "ROW_UNDECODABLE"
    assert len(result.facts) == 4, "坏文案不阻断其余 4 条抽取"
    multi = [c for c in result.clusters if len(c.member_fact_refs) > 1]
    assert len(multi) == 1
