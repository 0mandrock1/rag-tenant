"""Embedding backends.

Two implementations behind one protocol:

`FastEmbedEmbedder` wraps fastembed, which runs a quantised ONNX model on the
CPU through onnxruntime. It is the default. There is no torch in this
repository's dependency tree and there should never be: torch plus CUDA
userspace is well over a gigabyte, and on a 2 vCPU / 3 GB box it buys nothing
that a 130 MB ONNX model does not already provide.

`HashingEmbedder` is a deterministic offline stand-in with the same
dimensionality. It produces stable, content-dependent vectors with no model
download, which is what CI uses -- the isolation suite is about row visibility,
and it should not be able to fail because a model host was slow.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
from typing import Protocol, runtime_checkable

from .config import get_settings

log = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


@runtime_checkable
class Embedder(Protocol):
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts, returning unit-normalised vectors."""
        ...


def _normalise(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0.0:
        return vector
    return [v / norm for v in vector]


class HashingEmbedder:
    """Deterministic hashed bag-of-words projection.

    Not a semantic model: it captures lexical overlap only. That is enough for
    tests, which need vectors that are reproducible and that differ between
    different texts, and it makes test 4 in the isolation suite meaningful --
    an attacker crafting a query to collide with another tenant's content can
    do so exactly, because the mapping is public.
    """

    def __init__(self, dim: int = 384) -> None:
        self.dim = dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            vector = [0.0] * self.dim
            for token in _TOKEN_RE.findall(text.lower()):
                digest = hashlib.sha256(token.encode("utf-8")).digest()
                bucket = int.from_bytes(digest[:4], "big") % self.dim
                sign = 1.0 if digest[4] & 1 else -1.0
                vector[bucket] += sign
            out.append(_normalise(vector))
        return out


class FastEmbedEmbedder:
    """fastembed / ONNX runtime, CPU only.

    The model is loaded lazily on first embed rather than at import, so the
    unit test suite and `--help` never pay for it.
    """

    def __init__(
        self,
        model_name: str,
        dim: int,
        cache_dir: str = "",
        threads: int = 1,
    ) -> None:
        self.model_name = model_name
        self.dim = dim
        self.cache_dir = cache_dir
        self.threads = threads
        self._model = None
        self._lock = threading.Lock()

    def _ensure_model(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    from fastembed import TextEmbedding

                    log.info(
                        "loading embedding model %s (threads=%s)",
                        self.model_name,
                        self.threads,
                    )
                    kwargs = {
                        "model_name": self.model_name,
                        # Without this, onnxruntime sizes its pool from the
                        # host's core count and every worker oversubscribes the
                        # container's CPU quota.
                        "threads": self.threads,
                    }
                    if self.cache_dir:
                        kwargs["cache_dir"] = self.cache_dir
                    self._model = TextEmbedding(**kwargs)
        return self._model

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        model = self._ensure_model()
        vectors = [list(map(float, v)) for v in model.embed(texts)]
        for vector in vectors:
            if len(vector) != self.dim:
                raise RuntimeError(
                    f"model {self.model_name} returned dim {len(vector)}, "
                    f"schema expects {self.dim}"
                )
        # bge models are already normalised; normalising again is cheap and
        # makes the cosine distance in SQL correct regardless of model choice.
        return [_normalise(v) for v in vectors]


_embedder: Embedder | None = None
_embedder_lock = threading.Lock()


def get_embedder() -> Embedder:
    global _embedder
    if _embedder is None:
        with _embedder_lock:
            if _embedder is None:
                settings = get_settings()
                if settings.embedding_backend == "hash":
                    _embedder = HashingEmbedder(settings.embedding_dim)
                else:
                    _embedder = FastEmbedEmbedder(
                        settings.embedding_model,
                        settings.embedding_dim,
                        settings.embedding_cache_dir,
                        settings.embedding_threads,
                    )
    return _embedder


def set_embedder(embedder: Embedder | None) -> None:
    """Override the process embedder. Used by tests."""
    global _embedder
    _embedder = embedder


def to_pgvector(vector: list[float]) -> str:
    """Render a Python list as a pgvector literal."""
    return "[" + ",".join(f"{v:.7g}" for v in vector) + "]"
