"""Text embeddings: fastembed (bge-small, ONNX, CPU) or a deterministic fake for tests."""

from __future__ import annotations

import hashlib
import math
import re
import threading
from typing import Protocol, Sequence

DIM = 384
_BATCH = 16

# bge models retrieve better when queries (not passages) carry this instruction.
_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


class Embedder(Protocol):
    def passages(self, texts: Sequence[str]) -> list[list[float]]: ...
    def query(self, text: str) -> list[float]: ...


class FastEmbedder:
    def __init__(self, model_name: str, cache_dir: str | None):
        import onnxruntime
        from fastembed import TextEmbedding  # imported lazily: heavy

        # memd is local-only: switch off onnxruntime's telemetry before any session exists.
        if hasattr(onnxruntime, "disable_telemetry_events"):
            onnxruntime.disable_telemetry_events()
        self._model = TextEmbedding(model_name=model_name, cache_dir=cache_dir, threads=2)
        # onnxruntime sessions are thread-safe for inference, but keep
        # concurrent CPU use bounded on a 4-core host.
        self._lock = threading.Lock()

    def passages(self, texts: Sequence[str]) -> list[list[float]]:
        # Take the lock per batch, not per document, so query embeddings for the prompt hook
        # (which has a 3 s budget) aren't stuck behind a 400-chunk ingest.
        out: list[list[float]] = []
        texts = list(texts)
        for i in range(0, len(texts), _BATCH):
            with self._lock:
                out += [v.tolist() for v in self._model.embed(texts[i : i + _BATCH], batch_size=_BATCH)]
        return out

    def query(self, text: str) -> list[float]:
        with self._lock:
            return next(iter(self._model.embed([_QUERY_PREFIX + text]))).tolist()


class FakeEmbedder:
    """Hashed bag-of-words vectors: identical texts score 1.0, overlapping words score high."""

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * DIM
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            h = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big")
            v[h % DIM] += 1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def passages(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def query(self, text: str) -> list[float]:
        return self._vec(text)


def create(kind: str, model_name: str, cache_dir: str | None) -> Embedder:
    if kind == "fake":
        return FakeEmbedder()
    return FastEmbedder(model_name, cache_dir)
