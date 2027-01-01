"""Text embeddings: fastembed (bge-small, ONNX, CPU) or a deterministic fake for tests."""

from __future__ import annotations

import hashlib
import math
import re
import threading
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Protocol, Sequence

DIM = 384
_BATCH = 16

# bge models retrieve better when queries (not passages) carry this instruction.
_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


class Embedder(Protocol):
    def passages(self, texts: Sequence[str]) -> list[list[float]]: ...
    def query(self, text: str) -> list[float]: ...


class _QueryFirstGate:
    """One embedding at a time: queries first, then passage batches in arrival order.

    A plain lock isn't enough: a thread that releases and re-takes it in a loop can keep a
    waiting thread out for the whole loop. After MAX_QUERY_STREAK queries a waiting batch gets
    a turn, so constant searching can't block saves.
    """

    MAX_QUERY_STREAK = 8

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._busy = False
        self._queries_waiting = 0
        self._batches: deque[object] = deque()
        self._streak = 0

    def _batch_due(self) -> bool:
        return bool(self._batches) and self._streak >= self.MAX_QUERY_STREAK

    @contextmanager
    def query(self) -> Iterator[None]:
        with self._cond:
            self._queries_waiting += 1
            try:
                self._cond.wait_for(lambda: not self._busy and not self._batch_due())
                self._busy = True
                self._streak += 1
            finally:
                self._queries_waiting -= 1
        try:
            yield
        finally:
            self._release()

    @contextmanager
    def batch(self) -> Iterator[None]:
        turn = object()
        with self._cond:
            self._batches.append(turn)
            try:
                self._cond.wait_for(
                    lambda: not self._busy
                    and self._batches[0] is turn
                    and (not self._queries_waiting or self._batch_due())
                )
                self._busy = True
                self._streak = 0
            finally:
                self._batches.remove(turn)
        try:
            yield
        finally:
            self._release()

    def _release(self) -> None:
        with self._cond:
            self._busy = False
            self._cond.notify_all()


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
        self._gate = _QueryFirstGate()

    def passages(self, texts: Sequence[str]) -> list[list[float]]:
        # Take the gate per batch, not per document, so query embeddings for the prompt hook
        # (which has a 3 s budget) aren't stuck behind a 400-chunk ingest.
        out: list[list[float]] = []
        texts = list(texts)
        for i in range(0, len(texts), _BATCH):
            with self._gate.batch():
                out += [v.tolist() for v in self._model.embed(texts[i : i + _BATCH], batch_size=_BATCH)]
        return out

    def query(self, text: str) -> list[float]:
        with self._gate.query():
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
