"""语义打分通道（独立于词法通道，不可用时返回不可用而非 0）。

第二路检索是语义分。语义通道与词法通道（BM25，任务 35）独立实现：

- **可用时**返回 0–1 相似度（接口与词法通道对齐：``score(query, candidate)``）；
- **不可用时必须返回「不可用」标记（None）而不是 0 分**——否则「算不出」会被
  误当成「不相关」，把本该命中的先例过滤掉（融合层任务 38 对 None 的处理是
  跳过语义路并标注「本次未用语义」，而不是按 0 分淘汰）；
- 结果按文本摘要哈希落缓存，避免重复计算。

后端三态：

- ``embedding``：OpenAI-compatible ``/embeddings`` 端点（院内 MaaS 与云服务共用
  ``MODEL_BASE_URL`` / ``MODEL_API_KEY`` 配置面 + ``EMBEDDING_MODEL``）；未配置
  或请求失败 → 通道不可用（None + 原因）；
- ``local_tf``：确定性字符二元组 + ASCII 词袋余弦（离线轻量替身，仅用于测试
  与降级演示；**不是**最终对接方式——院内信息科单机装不起向量库与嵌入模型
  时，语义通道保持不可用，融合走纯词法+实体分支）；
- 未指定且无嵌入配置 → 默认不可用。
"""

from __future__ import annotations

import hashlib
import math
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ifh.engine.tokenize import tokenize_for_fts

#: 嵌入模型配置位（与 ModelGateway 共用 base_url/api_key 配置面）。
ENV_EMBEDDING_MODEL = "EMBEDDING_MODEL"

#: 缓存容量（条）：超出按插入顺序淘汰最旧。
CACHE_CAPACITY = 4096


@dataclass
class SemanticScoreUnavailable:
    """语义通道不可用标记（区别于 0 分：0 分是「算出来不相关」，这是「算不出」）。"""

    reason: str

    def __repr__(self) -> str:
        return f"<semantic-unavailable: {self.reason}>"


UNAVAILABLE = SemanticScoreUnavailable(reason="语义通道未配置")


def _cosine(left: Mapping[str, float], right: Mapping[str, float]) -> float:
    """稀疏向量余弦相似度（值域 0–1：词频非负）。"""
    if not left or not right:
        return 0.0
    common = set(left) & set(right)
    dot = sum(left[k] * right[k] for k in common)
    norm_left = math.sqrt(sum(v * v for v in left.values()))
    norm_right = math.sqrt(sum(v * v for v in right.values()))
    if norm_left == 0.0 or norm_right == 0.0:
        return 0.0
    return dot / (norm_left * norm_right)


def _tf_vector(text: str) -> Dict[str, float]:
    """词袋向量：分词 token 计数（确定性，离线可算）。"""
    vector: Dict[str, float] = {}
    for token in tokenize_for_fts(text):
        vector[token] = vector.get(token, 0.0) + 1.0
    return vector


class LocalTfBackend:
    """确定性词袋余弦后端（离线轻量替身，仅测试/降级演示用）。"""

    name = "local_tf"

    def available(self) -> bool:
        return True

    def unavailable_reason(self) -> str:
        return ""

    def score(self, query: str, candidate: str) -> float:
        return _cosine(_tf_vector(query), _tf_vector(candidate))


class EmbeddingBackend:
    """OpenAI-compatible /embeddings 后端；未配置或失败 → 不可用。"""

    name = "embedding"

    def __init__(self, *, base_url: str = "", api_key: str = "",
                 model: str = "", session: Optional[Any] = None) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self._session = session
        self._last_error = ""

    @classmethod
    def from_env(cls, *, session: Optional[Any] = None) -> "EmbeddingBackend":
        return cls(
            base_url=os.environ.get("MODEL_BASE_URL", "").strip(),
            api_key=os.environ.get("MODEL_API_KEY", "").strip(),
            model=os.environ.get(ENV_EMBEDDING_MODEL, "").strip()
            or os.environ.get("MODEL_NAME", "").strip(),
            session=session,
        )

    def available(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    def unavailable_reason(self) -> str:
        if self._last_error:
            return self._last_error
        missing = [name for name, value in (
            ("MODEL_BASE_URL", self.base_url), ("MODEL_API_KEY", self.api_key),
            (ENV_EMBEDDING_MODEL, self.model),
        ) if not value]
        if missing:
            return f"嵌入端点未配置：{'、'.join(missing)}"
        return "嵌入端点不可用"

    def _embed(self, text: str) -> Optional[List[float]]:
        session = self._session
        if session is None:
            try:
                import requests  # noqa: PLC0415
            except ImportError:
                self._last_error = "未安装 requests，嵌入后端不可用"
                return None
            session = requests.Session()
        try:
            response = session.post(
                f"{self.base_url.rstrip('/')}/embeddings",
                json={"model": self.model, "input": text},
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=(5.0, 30.0),
            )
            if getattr(response, "status_code", 200) >= 400:
                self._last_error = f"嵌入端点返回 HTTP {response.status_code}"
                return None
            payload = response.json()
            vector = payload["data"][0]["embedding"]
            return [float(v) for v in vector] if isinstance(vector, list) else None
        except Exception as exc:
            self._last_error = f"嵌入端点调用失败：{str(exc)[:120]}"
            return None

    def score(self, query: str, candidate: str) -> float:
        left = self._embed(query)
        right = self._embed(candidate)
        if left is None or right is None:
            raise SemanticChannelUnavailable(self.unavailable_reason())
        # 嵌入向量余弦（长度归一后点积即余弦；这里用通用余弦兜底）
        dot = sum(a * b for a, b in zip(left, right))
        norm_left = math.sqrt(sum(a * a for a in left))
        norm_right = math.sqrt(sum(b * b for b in right))
        if norm_left == 0.0 or norm_right == 0.0:
            return 0.0
        return dot / (norm_left * norm_right)


class SemanticChannelUnavailable(RuntimeError):
    """语义通道不可用（内部信号，由 SemanticScorer 捕获转成 None 标记）。"""


@dataclass
class SemanticScorer:
    """语义打分通道：可用性三态 + 摘要哈希缓存。"""

    backend: Any = None
    cache: Dict[str, float] = field(default_factory=dict)
    compute_count: int = 0

    def __post_init__(self) -> None:
        if self.backend is None:
            self.backend = LocalTfBackend()

    @classmethod
    def from_env(cls, *, session: Optional[Any] = None) -> "SemanticScorer":
        """按配置面解析后端：有嵌入配置用 embedding，否则通道不可用。"""
        backend = EmbeddingBackend.from_env(session=session)
        if backend.available():
            return cls(backend=backend)
        return cls(backend=_UnavailableBackend(backend.unavailable_reason()))

    @property
    def available(self) -> bool:
        return self.backend.available()

    def unavailable_reason(self) -> str:
        return self.backend.unavailable_reason()

    @staticmethod
    def cache_key(query: str, candidate: str) -> str:
        """缓存键：双向文本摘要哈希（顺序敏感，避免 A↔B 误命中）。"""
        seed = f"{query}\x00{candidate}"
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]

    def score(self, query: str, candidate: str) -> Optional[float]:
        """语义相似度 0–1；通道不可用返回 None（**不是 0**）。"""
        if not self.available:
            return None
        key = self.cache_key(query, candidate)
        if key in self.cache:
            return self.cache[key]
        try:
            value = float(self.backend.score(query, candidate))
        except SemanticChannelUnavailable:
            return None
        except Exception:
            return None
        value = max(0.0, min(1.0, value))  # 收敛到 0–1
        self.compute_count += 1
        if len(self.cache) >= CACHE_CAPACITY:
            oldest = next(iter(self.cache))
            del self.cache[oldest]
        self.cache[key] = value
        return value

    def score_batch(self, query: str, candidates: Sequence[str]) -> List[Optional[float]]:
        """批量打分：逐条返回 0–1 或 None（不可用）。"""
        return [self.score(query, candidate) for candidate in candidates]


class _UnavailableBackend:
    """显式不可用后端（from_env 无嵌入配置时的默认态）。"""

    name = "unavailable"

    def __init__(self, reason: str) -> None:
        self._reason = reason

    def available(self) -> bool:
        return False

    def unavailable_reason(self) -> str:
        return self._reason

    def score(self, query: str, candidate: str) -> float:
        raise SemanticChannelUnavailable(self._reason)