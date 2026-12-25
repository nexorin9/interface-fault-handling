"""BM25 打分与归一化（折算到 0–1 再参与融合）。

检索融合的第一路是 BM25（任务 38 的融合公式接入）。源产品把 BM25 折算到
0–1 再参与融合，本项目照抄归一化口径，只把向量库载体换成 FTS5：

- SQLite ``bm25()`` 返回**越小越相关**的排序值（通常为负），先反转成
  「越大越相关」的相关度 ``relevance = -bm25``；
- ``normalize_bm25`` 按语料分位把原始分值折算到 0–1：
  分位截断（默认 p5–p95，防离群分压扁主体）→ 线性归一；
- 边界行为写死，不除零：
  - 全同分语料（分位区间退化）：相关度 > 0 → 全 1.0；全 0 → 全 0.0；
  - 单条命中：得 1.0（唯一相关者就是最相关者）；
  - 空结果集：返回空列表。

折算参数写进配置常量并登记 ``cluster.THRESHOLD_REGISTRY``（便于事后解释
「这条为什么是这个分」）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence

#: 分位截断参数（阈值登记表 bm25.normalization 条目引用）。
BM25_QUANTILE_LOW = 0.05
BM25_QUANTILE_HIGH = 0.95


def bm25_to_relevance(bm25_score: float) -> float:
    """SQLite bm25() 排序值 → 相关度（越小越相关 → 反转成越大越相关）。"""
    return -float(bm25_score)


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    """线性插值分位数（无 numpy 依赖，statistics 口径）。"""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    position = q * (len(sorted_values) - 1)
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    fraction = position - lower
    return float(sorted_values[lower]) + fraction * (float(sorted_values[upper]) - float(sorted_values[lower]))


def normalize_bm25(raw_scores: Sequence[float]) -> List[float]:
    """把一批 bm25 原始分折算到 0–1（越大越相关）。

    边界行为（写死，不除零）：

    - 空输入 → 空列表；
    - 全同分（分位区间退化）：相关度 > 0 → 全 1.0；全 0 → 全 0.0；
    - 正常语料：p5–p95 分位截断后线性归一，值域恒 [0, 1]。
    """
    if not raw_scores:
        return []
    relevances = [bm25_to_relevance(score) for score in raw_scores]
    single = len(relevances) == 1
    if single:
        # 单条命中得 1.0（全 0 相关度除外：没有信息量不给分）
        return [1.0 if relevances[0] > 0 else 0.0]

    ordered = sorted(relevances)
    low = _quantile(ordered, BM25_QUANTILE_LOW)
    high = _quantile(ordered, BM25_QUANTILE_HIGH)
    if high <= low:
        # 全同分语料：分位区间退化 → 确定行为，不除零
        value = 1.0 if ordered[0] > 0 else 0.0
        return [value] * len(relevances)
    normalized: List[float] = []
    for relevance in relevances:
        clamped = min(max(relevance, low), high)
        normalized.append((clamped - low) / (high - low))
    return normalized


def annotate_hits(hits: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """给一批 FTS 命中补上 relevance 与 normalized_score（按相关度降序稳定排序）。"""
    if not hits:
        return []
    raw_scores = [float(hit.get("score", 0.0)) for hit in hits]
    normalized = normalize_bm25(raw_scores)
    annotated: List[Dict[str, Any]] = []
    for hit, norm_score, raw in zip(hits, normalized, raw_scores):
        row = dict(hit)
        row["relevance"] = bm25_to_relevance(raw)
        row["normalized_score"] = round(norm_score, 6)
        annotated.append(row)
    # 相关度降序；同相关度按 fact_id 升序（稳定、可复现）
    annotated.sort(key=lambda row: (-row["relevance"], str(row.get("fact_id", ""))))
    return annotated