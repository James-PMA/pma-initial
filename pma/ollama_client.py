"""Ollama embedding 客户端。

两个实现共用同一接口：
  - OllamaEmbedder  : 真实 /api/embed（P1 真实连通性验证与 seed/eval 用它）
  - MockEmbedder    : 确定性伪向量（单测用它，不依赖网络）

约束 5 要求单测用 MockClient，但 P0/P1 必须验证真实 Ollama 连通性，故两者都保留，
由 tests/test_ollama_real.py 显式跑真实路径。
"""
from __future__ import annotations

import hashlib
import json
import math
import urllib.error
import urllib.request
from typing import Protocol, Sequence

from .config import EMBED_DIM, EMBED_MODEL, EMBED_TIMEOUT_S, OLLAMA_BASE


class Embedder(Protocol):
    model: str
    dim: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class EmbedError(RuntimeError):
    pass


def _l2(vec: Sequence[float]) -> float:
    return math.sqrt(sum(x * x for x in vec))


class OllamaEmbedder:
    def __init__(self, base: str = OLLAMA_BASE, model: str = EMBED_MODEL, dim: int = EMBED_DIM):
        self.base = base.rstrip("/")
        self.model = model
        self.dim = dim

    def embed(self, texts: Sequence[str], *, timeout_s: float = EMBED_TIMEOUT_S) -> list[list[float]]:
        if not texts:
            return []
        payload = json.dumps({"model": self.model, "input": list(texts)}).encode()
        req = urllib.request.Request(
            f"{self.base}/api/embed",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as exc:  # 模型缺失等
            raise EmbedError(f"ollama embed HTTP {exc.code}: {exc.read()[:200]!r}") from exc
        except Exception as exc:
            raise EmbedError(f"ollama embed failed: {exc}") from exc

        vectors = data.get("embeddings")
        if not vectors or len(vectors) != len(texts):
            raise EmbedError(f"unexpected embed response keys={list(data)} n={len(vectors or [])}")
        for vec in vectors:
            if len(vec) != self.dim:
                raise EmbedError(f"embedding dim mismatch: got {len(vec)} expect {self.dim}")
        return vectors


class MockEmbedder:
    """确定性「哈希词袋」向量：供单测使用，不依赖网络。

    用字符 bigram / 拉丁词做 hashing trick 打到固定维度再 L2 归一化。
    选它而不是随机向量，是因为检索测试需要「文本越相近余弦越高」这一性质；
    纯随机向量会让向量通道在单测里恒不命中，等于没测。
    真实语义质量以 nomic-embed-text 为准（见 tests/test_ollama_real.py 与 eval）。
    """

    def __init__(self, dim: int = EMBED_DIM, model: str = "mock-hash-bow"):
        self.dim = dim
        self.model = model
        self.calls: list[list[str]] = []

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        from .text import cjk_bigrams, latin_tokens

        self.calls.append(list(texts))
        out = []
        for text in texts:
            vec = [0.0] * self.dim
            tokens = cjk_bigrams(text) + latin_tokens(text)
            for token in tokens:
                digest = hashlib.sha256(token.encode("utf-8")).digest()
                idx = int.from_bytes(digest[:4], "big") % self.dim
                sign = 1.0 if digest[4] % 2 == 0 else -1.0
                vec[idx] += sign
            norm = _l2(vec) or 1.0
            out.append([x / norm for x in vec])
        return out


def get_embedder(kind: str = "real") -> Embedder:
    if kind == "mock":
        return MockEmbedder()
    if kind == "real":
        return OllamaEmbedder()
    raise ValueError(f"unknown embedder kind: {kind} (expect real|mock)")


def embedding_model_id(embedder: Embedder) -> str:
    """落库用的模型标识：换模型必须重算向量，否则余弦不可比。"""
    return f"{embedder.model}:{embedder.dim}"
