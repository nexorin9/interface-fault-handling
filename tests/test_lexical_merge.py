"""任务 24：跨措辞归并的确定性词法基线测试。

断言组对齐 task.json id 24 的 steps：四类同义文案两两可归为一簇、语义相近但
根因不同的文案不被归并、模型不可达时该层仍出候选簇并标注「本次未用模型」。
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from ifh.engine.lexical import (
    LEXICAL_TEMPLATES,
    MERGE_THRESHOLD,
    extract_features,
    lexical_merge,
    pair_score,
)

IFACE = "HIS-ORDER-SUBMIT"


def _fact(text: str, *, raw: str = "", iface: str = IFACE, digest: str = "") -> Dict[str, Any]:
    return {
        "interface_code": iface,
        "raw_error_code": raw,
        "error_text": text,
        "payload_digest": digest,
    }


FOUR_PHRASINGS = [
    _fact("调用订单提交接口时数据库连接超时，等待 30 秒后仍未获得连接", raw="ORA-12154"),
    _fact("中间件日志提示 ORA-12154 TNS-12535 握手失败", raw="ORA-12535"),
    _fact("获取连接等待超时，连接池耗尽，无空闲连接", raw=""),
    _fact("事务锁等待超时，回滚后重试", raw=""),
]


def test_four_phrasings_merge_into_one_cluster():
    """四类不共享关键词的同根因文案两两可归为一簇（连接超时/ORA-12154/连接池耗尽/锁等待超时）。"""
    clusters = lexical_merge(FOUR_PHRASINGS)
    assert len(clusters) == 1, f"应归为一簇，实际 {len(clusters)} 簇：{[c.to_dict() for c in clusters]}"
    assert sorted(clusters[0].member_indices) == [0, 1, 2, 3]
    assert clusters[0].family == "resource_wait"
    # 理由可解释：模板族/别名/接口/时间特征至少命中其一二
    assert clusters[0].note


def test_pairwise_scores_above_threshold_for_four_phrasings():
    """两两得分均 ≥ 阈值（逐对可归并，不是靠传递性凑出来的）。"""
    features = [extract_features(f, i) for i, f in enumerate(FOUR_PHRASINGS)]
    for i in range(len(features)):
        for j in range(i + 1, len(features)):
            score, reasons = pair_score(features[i], features[j])
            assert score >= MERGE_THRESHOLD, \
                f"对 ({i},{j}) 得分 {score} < {MERGE_THRESHOLD}：{reasons}"


def test_semantically_close_different_root_cause_not_merged():
    """语义相近但根因不同的文案不被归并（鉴权 vs 连接超时、报文 vs 连接池）。"""
    facts = [
        _fact("调用订单提交接口时数据库连接超时", raw="ORA-12154"),
        _fact("接口认证失败：用户名/口令无效，请核对口令轮换记录", raw="ORA-01017"),
        _fact("报告回传校验失败：缺少必填字段 reportType", raw=""),
        _fact("影像上传连接池耗尽，无空闲连接", raw=""),
    ]
    clusters = lexical_merge(facts)
    cluster_of = {idx: c.cluster_id for c in clusters for idx in c.member_indices}
    # 连接超时与认证失败不同簇
    assert cluster_of[0] != cluster_of[1]
    # 报文校验与连接池不同簇
    assert cluster_of[2] != cluster_of[3]
    # 连接超时与连接池同属资源等待族 → 同簇（跨措辞同根因）
    assert cluster_of[0] == cluster_of[3]


def test_model_unreachable_still_produces_clusters_with_annotation():
    """模型不可达时该层仍出候选簇，并标注「本次未用模型」。"""
    clusters = lexical_merge(FOUR_PHRASINGS[:2])
    assert clusters
    for cluster in clusters:
        assert cluster.model_used is False
        assert "本次未用模型" in cluster.note


def test_digest_strong_signal_merges_across_families():
    """报文摘要相同是最强复发信号：跨模板族也归并。"""
    shared = "a1b2c3d4e5f6a7b8"
    facts = [
        _fact("数据库连接超时", raw="ORA-12154", digest=shared),
        _fact("接口认证失败：口令无效", raw="ORA-01017", digest=shared),
    ]
    clusters = lexical_merge(facts)
    assert len(clusters) == 1
    assert any("报文摘要相同" in r for c in clusters for r in [c.note])


def test_threshold_boundary_behavior():
    """阈值边界：恰好等于阈值归并（>=），低于阈值不归并。"""
    # 同族同接口、无共享时间特征：0.5 + 0.1 = 0.6 → 归并（含等号）
    at_boundary = [
        _fact("数据库连接超时", raw="ORA-12154"),       # temporal: timeout_window
        _fact("连接池耗尽，无空闲连接", raw=""),          # temporal: 无
    ]
    clusters = lexical_merge(at_boundary)
    assert len(clusters) == 1, "恰好 0.6 应归并（>= 阈值）"

    # 同族不同接口、无共享时间特征：0.5 < 0.6 → 不归并
    below = [
        _fact("数据库连接超时", raw="ORA-12154", iface="HIS-ORDER-SUBMIT"),
        _fact("连接池耗尽，无空闲连接", raw="", iface="LIS-REPORT-QUERY"),
    ]
    clusters2 = lexical_merge(below)
    assert len(clusters2) == 2, "0.5 低于阈值不应归并"


def test_templates_carry_source_and_vendor_scope():
    """每条句式模板注明来源与适用厂商范围（人工维护纪律）。"""
    assert len(LEXICAL_TEMPLATES) >= 5
    for template in LEXICAL_TEMPLATES:
        assert template.family
        assert template.patterns
        assert template.vendor_scope.strip(), f"{template.family} 缺适用厂商范围"
        assert template.source.strip(), f"{template.family} 缺来源说明"


def test_single_fact_forms_own_cluster_marked_for_human():
    """单条无同族候选：自成一簇并标注需人工裁定，不硬凑。"""
    facts = [_fact("接口认证失败：用户名/口令无效", raw="ORA-01017")]
    clusters = lexical_merge(facts)
    assert len(clusters) == 1
    assert clusters[0].member_indices == [0]
    assert "需人工裁定" in clusters[0].note or "无同族候选" in clusters[0].note