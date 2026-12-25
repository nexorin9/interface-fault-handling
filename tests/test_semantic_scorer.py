"""任务 36：语义打分通道测试。

断言组对齐 task.json id 36 的 steps：可用时返回有效分、不可用时返回不可用标记
而非 0、缓存命中不重复计算；另加接口与词法通道对齐、批量打分、缓存键顺序敏感。
"""

from __future__ import annotations

from typing import Any, List, Optional

import pytest

from ifh.engine.semantic import (
    EmbeddingBackend,
    LocalTfBackend,
    SemanticScorer,
    _UnavailableBackend,
)

QUERY = "数据库连接超时"
CANDIDATE_RELATED = "订单提交接口连接超时，等待 30 秒"
CANDIDATE_UNRELATED = "报告回传缺少必填字段 reportType"


def test_available_backend_returns_valid_score():
    """可用时返回 0–1 有效分；相关文本分高于无关文本。"""
    scorer = SemanticScorer(backend=LocalTfBackend())
    assert scorer.available is True
    related = scorer.score(QUERY, CANDIDATE_RELATED)
    unrelated = scorer.score(QUERY, CANDIDATE_UNRELATED)
    assert related is not None and unrelated is not None
    assert 0.0 <= related <= 1.0 and 0.0 <= unrelated <= 1.0
    assert related > unrelated, "相关候选的语义分应高于无关候选"
    # 与自身完全相同 → 1.0
    assert scorer.score(QUERY, QUERY) == pytest.approx(1.0)


def test_unavailable_returns_none_not_zero():
    """不可用时返回不可用标记 None，而不是 0 分（算不出 ≠ 不相关）。"""
    scorer = SemanticScorer(backend=_UnavailableBackend("嵌入端点未配置"))
    assert scorer.available is False
    result = scorer.score(QUERY, CANDIDATE_RELATED)
    assert result is None, "不可用必须返回 None 而非 0"
    assert result != 0
    assert scorer.unavailable_reason() == "嵌入端点未配置"
    # 批量打分同样逐条 None
    assert scorer.score_batch(QUERY, [CANDIDATE_RELATED, CANDIDATE_UNRELATED]) == [None, None]


def test_embedding_backend_unconfigured_is_unavailable(monkeypatch):
    """嵌入后端未配置（环境变量缺失）→ 通道不可用，给出配置指引。"""
    for name in ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME", "EMBEDDING_MODEL"):
        monkeypatch.delenv(name, raising=False)
    backend = EmbeddingBackend.from_env()
    assert backend.available() is False
    reason = backend.unavailable_reason()
    assert "MODEL_BASE_URL" in reason or "嵌入端点未配置" in reason
    scorer = SemanticScorer.from_env()
    assert scorer.available is False
    assert scorer.score(QUERY, CANDIDATE_RELATED) is None


def test_embedding_backend_failure_degrades_to_unavailable():
    """嵌入端点调用失败（网络/协议错）→ 不炸、返回 None 标记。"""
    class FailingSession:
        def post(self, *args: Any, **kwargs: Any):
            raise TimeoutError("embedding endpoint timed out")

    backend = EmbeddingBackend(base_url="https://maas.internal/v1", api_key="K",
                               model="embed-1", session=FailingSession())
    assert backend.available() is True  # 配置齐备
    scorer = SemanticScorer(backend=backend)
    result = scorer.score(QUERY, CANDIDATE_RELATED)
    assert result is None, "端点失败时返回不可用标记而非 0 分"
    assert "嵌入端点" in backend.unavailable_reason() or "失败" in backend.unavailable_reason()


def test_embedding_backend_success_returns_score():
    """嵌入端点可用时返回 0–1 余弦分（替身会话，仅测试数据层）。"""
    class FakeEmbeddingSession:
        def post(self, url: str, *, json: Any = None, headers: Any = None, timeout: Any = None):
            text = json["input"]
            # 确定性假嵌入：按字符哈希造 8 维向量（相关文本共享更多字符 → 余弦更高）
            vector = [float((ord(ch) % 7) + 1) for ch in text[:8]]
            norm = sum(v * v for v in vector) ** 0.5 or 1.0
            vector = [v / norm for v in vector]

            class Response:
                status_code = 200

                def json(self):
                    return {"data": [{"embedding": vector}]}

            return Response()

    backend = EmbeddingBackend(base_url="https://maas.internal/v1", api_key="K",
                               model="embed-1", session=FakeEmbeddingSession())
    scorer = SemanticScorer(backend=backend)
    result = scorer.score(QUERY, CANDIDATE_RELATED)
    assert result is not None
    assert 0.0 <= result <= 1.0


def test_cache_hit_does_not_recompute():
    """缓存命中不重复计算：同一对文本第二次打分不再调用后端。"""
    class CountingBackend(LocalTfBackend):
        def __init__(self) -> None:
            self.calls = 0

        def score(self, query: str, candidate: str) -> float:
            self.calls += 1
            return super().score(query, candidate)

    backend = CountingBackend()
    scorer = SemanticScorer(backend=backend)
    first = scorer.score(QUERY, CANDIDATE_RELATED)
    assert backend.calls == 1
    second = scorer.score(QUERY, CANDIDATE_RELATED)
    assert backend.calls == 1, "缓存命中不得重复计算"
    assert second == first
    # 不同文本对不误命中缓存
    scorer.score(QUERY, CANDIDATE_UNRELATED)
    assert backend.calls == 2
    assert scorer.compute_count == 2


def test_cache_key_is_order_sensitive():
    """缓存键双向文本顺序敏感：(A,B) 与 (B,A) 不共享缓存。"""
    key_ab = SemanticScorer.cache_key(QUERY, CANDIDATE_RELATED)
    key_ba = SemanticScorer.cache_key(CANDIDATE_RELATED, QUERY)
    assert key_ab != key_ba
    assert len(key_ab) == 32


def test_interface_aligned_with_lexical_channel():
    """接口与词法通道对齐：score(query, candidate) → Optional[float]，
    0 分与 None 语义不同（0＝算出来不相关；None＝算不出）。"""
    scorer = SemanticScorer(backend=LocalTfBackend())
    zero_score = scorer.score(QUERY, "")  # 空候选 → 0.0（算出来了，不相关）
    assert zero_score == 0.0
    unavailable = SemanticScorer(backend=_UnavailableBackend("x")).score(QUERY, CANDIDATE_RELATED)
    assert unavailable is None
    # 两者在融合层（任务 38）待遇不同：0 分参与比较，None 跳过语义路
    assert zero_score != unavailable