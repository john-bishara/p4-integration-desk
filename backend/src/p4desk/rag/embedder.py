"""Embedders: a lazy fastembed wrapper for real use and a deterministic hashing fake for tests."""

import hashlib
import math
import re
from typing import Any, Protocol

from p4desk.core.config import Settings

MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DIM = 384

_TOKEN = re.compile(r"\w+", re.UNICODE)


class Embedder(Protocol):
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class FastEmbedder:
    dim = DIM

    def __init__(self, model: str = MODEL_NAME) -> None:
        self.model_name = model
        self._model: Any = None

    def embed(self, texts: list[str]) -> list[list[float]]:
        if self._model is None:  # lazy: importing/loading downloads the ONNX model on first use
            from fastembed import TextEmbedding

            self._model = TextEmbedding(model_name=self.model_name)
        return [[float(x) for x in v] for v in self._model.embed(texts)]


class FakeEmbedder:
    """Hashes lower-cased word tokens into buckets, L2-normalised. Deterministic, no downloads."""

    dim = DIM

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    def _one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for tok in _TOKEN.findall(text.lower()):
            h = int.from_bytes(hashlib.blake2b(tok.encode(), digest_size=8).digest(), "big")
            vec[h % self.dim] += 1.0
        norm = math.sqrt(sum(x * x for x in vec))
        if norm == 0.0:
            vec[0] = 1.0
            return vec
        return [x / norm for x in vec]


def make_embedder(settings: Settings) -> Embedder:
    return FakeEmbedder() if settings.embedder == "fake" else FastEmbedder()
