"""Optional offline second-stage cross-encoder reranking.

Off by default (`MEMD_RERANKER=""` / `"none"`). Supports `"fastembed"` (ONNX on CPU,
telemetry disabled, bounded threads) and `"fake"` (deterministic lexical overlap for tests).
"""

from __future__ import annotations

import re
import threading
from typing import Protocol, Sequence

DEFAULT_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"
DEFAULT_TOP_K = 30
MAX_QUERY_CHARS = 1000
MAX_PASSAGE_CHARS = 2000
_BATCH = 16
_WORD_RE = re.compile(r"[a-z0-9]+")


class Reranker(Protocol):
    def score(self, query: str, passages: Sequence[str]) -> list[float]: ...


class OnnxReranker:
    """Offline ONNX cross-encoder reranker via fastembed."""

    def __init__(self, model_name: str = DEFAULT_MODEL, cache_dir: str | None = None):
        import onnxruntime
        from fastembed.rerank.cross_encoder import TextCrossEncoder  # imported lazily: heavy

        if hasattr(onnxruntime, "disable_telemetry_events"):
            onnxruntime.disable_telemetry_events()
        try:
            self._model = TextCrossEncoder(model_name=model_name, cache_dir=cache_dir, threads=2)
        except Exception as exc:
            raise RuntimeError(
                f"failed to load reranker model {model_name!r} from {cache_dir!r}; "
                "with HF_HUB_OFFLINE=1, pre-cache the model in the image or MEMD_MODEL_DIR"
            ) from exc
        self._lock = threading.Lock()

    def score(self, query: str, passages: Sequence[str]) -> list[float]:
        items = list(passages)
        if not items:
            return []
        # Acquire/release the lock per batch so short calls can interleave on CPU.
        out: list[float] = []
        for i in range(0, len(items), _BATCH):
            batch = items[i : i + _BATCH]
            with self._lock:
                out.extend(float(s) for s in self._model.rerank(query, batch))
        return out


class FakeReranker:
    """Deterministic lexical-overlap reranker for tests (higher = more query term matches)."""

    def score(self, query: str, passages: Sequence[str]) -> list[float]:
        q_terms = set(_WORD_RE.findall(query.lower()))
        if not q_terms:
            return [0.0 for _ in passages]
        out: list[float] = []
        for text in passages:
            p_terms = set(_WORD_RE.findall(text.lower()))
            overlap = len(q_terms & p_terms)
            # Favor higher recall of query terms, breaking ties with tighter precision.
            out.append(round(overlap / len(q_terms) + 0.05 * (overlap / (len(p_terms) or 1)), 6))
        return out


def create(kind: str, model_name: str = DEFAULT_MODEL, cache_dir: str | None = None) -> Reranker | None:
    """Instantiate the configured reranker, or return None when disabled."""
    norm = (kind or "").strip().lower()
    if norm in ("", "none", "off"):
        return None
    if norm == "fake":
        return FakeReranker()
    if norm == "fastembed":
        return OnnxReranker(model_name=model_name, cache_dir=cache_dir)
    raise ValueError(f"unsupported MEMD_RERANKER value {kind!r} (expected '', 'none', 'fastembed', or 'fake')")
