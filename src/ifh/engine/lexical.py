"""跨措辞归并的确定性词法基线（模型不可达时归并不能停摆）。

模型不可达或被限流时归并仍要能跑：先用时间特征、厂商错误码别名、句式模板把
「连接超时」「ORA-12154」「连接池耗尽」「锁等待超时」这类**不共享关键词**的
文案聚到一起。模型是增强层，不是唯一路径——这正是模型相对规则不可替代之处
的对照面（任务 31 的基线对拍用本层做确定性侧）。

打分口径（权重写进配置，改动须留痕进阈值登记表）：

- 句式模板族相同 → 基础分 0.5；
- 厂商码别名命中（标准化码相同）→ 加分 0.3；
- 报文摘要相同 → 强加分 0.9（同一份请求报同一个错，是最强复发信号）；
- 接口码相同 → 弱加分 0.1；
- 时间特征相同（等待 N 秒 / 超时窗口等）→ 弱加分 0.1。

归并阈值默认 0.6：低于阈值不自动归并（标「需人工裁定」由任务 25 的置信度
排序承接）。本层输出候选簇并标注「本次未用模型」，**不自动写回、不自动推进状态**。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ifh.engine.normalize import normalize_error_code

#: 打分权重（阈值登记表 v1：2026-12 起生效；依据＝金标准 N/P 族行为约束 +
#: 院内错误文案脱敏抽样；改动须记 progress.txt）。
WEIGHT_TEMPLATE_FAMILY = 0.5
WEIGHT_ALIAS_HIT = 0.3
WEIGHT_DIGEST_STRONG = 0.9
WEIGHT_INTERFACE = 0.1
WEIGHT_TEMPORAL = 0.1

#: 归并阈值：两两得分 ≥ 阈值才归为同一候选簇。
MERGE_THRESHOLD = 0.6


@dataclass(frozen=True)
class LexicalTemplate:
    """句式模板：每条注明来源与适用厂商范围（人工维护纪律）。"""

    family: str
    patterns: Tuple[str, ...]
    vendor_scope: str
    source: str


#: 时间特征词典（「等待 30 秒」「凌晨批处理」这类时间窗口特征）。
TEMPORAL_FEATURE_RES: Tuple[Tuple[str, re.Pattern], ...] = (
    ("wait_seconds", re.compile(r"等待\s*\d+\s*秒")),
    ("timeout_window", re.compile(r"(超时|timed?\s*out|timeout)", re.IGNORECASE)),
    ("batch_window", re.compile(r"(凌晨|批处理|夜间|日结)")),
    ("retry_window", re.compile(r"(重试|retry)", re.IGNORECASE)),
)

#: 句式模板族（顺序即优先级：特指族在前，泛化资源等待族在后）。
#: 注意：「连接超时/连接池耗尽/锁等待超时」同属资源等待族——它们不共享关键词，
#: 但共享「等待资源超时」这一根因族，正是要归并的跨措辞场景。
LEXICAL_TEMPLATES: Tuple[LexicalTemplate, ...] = (
    LexicalTemplate(
        family="auth",
        patterns=("认证失败", "凭据无效", "用户名", "口令", "密码", "credential",
                  "invalid username", "logon denied", "ORA-01017", "AUTH-401"),
        vendor_scope="Oracle / 医保前置机 / 通用鉴权",
        source="现场核对·ESB 错误文案脱敏抽样 + 厂商手册鉴权码段",
    ),
    LexicalTemplate(
        family="gateway",
        patterns=("bad gateway", "502", "504", "网关超时", "gateway time-out",
                  "上游", "upstream", "HTTP_502", "HTTP_504", "GW-TIMEOUT", "E502"),
        vendor_scope="nginx / ESB 网关 / 预约平台网关",
        source="现场核对·nginx 错误页脱敏抽样 + 厂商手册网关码段",
    ),
    LexicalTemplate(
        family="message",
        patterns=("缺字段", "缺少必填", "校验失败", "报文", "reportType", "template",
                  "V-1001", "回传"),
        vendor_scope="LIS 厂商 / EMR 厂商 / 通用报文校验",
        source="现场核对·LIS 回传校验文案脱敏抽样 + 厂商手册报文码段",
    ),
    LexicalTemplate(
        family="network",
        patterns=("防火墙", "白名单", "网络不通", "无法解析", "connect identifier",
                  "listener", "监听"),
        vendor_scope="网络组 / Oracle TNS",
        source="现场核对·ESB 组网络类工单脱敏抽样",
    ),
    LexicalTemplate(
        family="resource_wait",
        patterns=("连接超时", "连接池", "无空闲连接", "池耗尽", "锁等待", "死锁",
                  "会话已满", "会话数", "最大连接数", "timed out", "timeout",
                  "握手失败", "ORA-12154", "ORA-12535", "ORA-00020", "ORA-01581",
                  "ORA-00060", "LW-TIMEOUT", "POOL-01", "MED-SESS-FULL", "SocketTimeout",
                  "SQLTimeout"),
        vendor_scope="Oracle / JDBC 驱动 / 医保前置机 / LIS 报告索引",
        source="现场核对·ESB 错误文案脱敏抽样 + 厂商手册资源类码段（金标准 P01-P30 同根因跨措辞行为约束）",
    ),
)


@dataclass
class LexicalFeature:
    """一条事实的词法特征。"""

    index: int
    interface_code: str
    normalized_code: str
    payload_digest: str
    family: str = ""
    temporal: Set[str] = field(default_factory=set)
    text: str = ""


@dataclass
class LexicalCluster:
    """词法基线产出的候选簇（只进待确认，不自动写回）。"""

    cluster_id: str
    member_indices: List[int]
    family: str
    note: str = ""
    model_used: bool = False  # 词法基线不用模型；标注「本次未用模型」

    def to_dict(self) -> Dict[str, object]:
        return {
            "cluster_id": self.cluster_id,
            "member_indices": list(self.member_indices),
            "family": self.family,
            "note": self.note,
            "model_used": self.model_used,
        }


def extract_features(fact: Mapping[str, object], index: int) -> LexicalFeature:
    """从一条事实提取词法特征（接口码 / 标准化码 / 摘要 / 模板族 / 时间特征）。"""
    text = str(fact.get("error_text") or "")
    raw_code = str(fact.get("raw_error_code") or "")
    normalized = normalize_error_code(raw_code, text)
    family = ""
    for template in LEXICAL_TEMPLATES:
        if any(pattern.lower() in text.lower() for pattern in template.patterns):
            family = template.family
            break
    temporal: Set[str] = set()
    for name, pattern in TEMPORAL_FEATURE_RES:
        if pattern.search(text):
            temporal.add(name)
    return LexicalFeature(
        index=index,
        interface_code=str(fact.get("interface_code") or ""),
        normalized_code=normalized.normalized_error_code,
        payload_digest=str(fact.get("payload_digest") or ""),
        family=family,
        temporal=temporal,
        text=text,
    )


def pair_score(left: LexicalFeature, right: LexicalFeature) -> Tuple[float, List[str]]:
    """两条事实的词法归并得分与理由（理由进候选簇，便于人工复核）。"""
    score = 0.0
    reasons: List[str] = []
    if left.family and left.family == right.family:
        score += WEIGHT_TEMPLATE_FAMILY
        reasons.append(f"句式模板族相同（{left.family}）")
    if left.normalized_code and left.normalized_code == right.normalized_code:
        score += WEIGHT_ALIAS_HIT
        reasons.append(f"厂商码别名命中（{left.normalized_code}）")
    if left.payload_digest and left.payload_digest == right.payload_digest:
        score += WEIGHT_DIGEST_STRONG
        reasons.append("报文摘要相同（强信号）")
    if left.interface_code and left.interface_code == right.interface_code:
        score += WEIGHT_INTERFACE
        reasons.append("接口码相同")
    shared_temporal = left.temporal & right.temporal
    if shared_temporal:
        score += WEIGHT_TEMPORAL
        reasons.append(f"时间特征相同（{'、'.join(sorted(shared_temporal))}）")
    return score, reasons


class _UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def lexical_merge(
    facts: Sequence[Mapping[str, object]],
    *,
    threshold: float = MERGE_THRESHOLD,
) -> List[LexicalCluster]:
    """对一批事实做词法归并：两两打分 → 并查集 → 候选簇列表。

    低于阈值的对不自动归并；单条成簇的事实 note 标「无同族候选，需人工裁定」。
    """
    features = [extract_features(fact, i) for i, fact in enumerate(facts)]
    union = _UnionFind(len(features))
    pair_reasons: Dict[Tuple[int, int], List[str]] = {}

    for i in range(len(features)):
        for j in range(i + 1, len(features)):
            score, reasons = pair_score(features[i], features[j])
            if score >= threshold:
                union.union(i, j)
                pair_reasons[(i, j)] = reasons

    groups: Dict[int, List[int]] = {}
    for feature in features:
        groups.setdefault(union.find(feature.index), []).append(feature.index)

    clusters: List[LexicalCluster] = []
    for root, members in sorted(groups.items()):
        head = features[members[0]]
        reasons: List[str] = []
        for i, j in pair_reasons.items():
            if i[0] in members and i[1] in members:
                reasons.extend(j)
        note = "；".join(dict.fromkeys(reasons)) if reasons else "无同族候选"
        # 词法基线不依赖模型：结果上标注「本次未用模型」（模型增强在任务 9 叠加）
        note += "；本次未用模型（词法基线）"
        clusters.append(
            LexicalCluster(
                cluster_id=f"lex-{head.family or 'mixed'}-{root}",
                member_indices=sorted(members),
                family=head.family or "mixed",
                note=note,
                model_used=False,
            )
        )
    clusters.sort(key=lambda c: (-len(c.member_indices), c.cluster_id))
    return clusters