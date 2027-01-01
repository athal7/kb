"""Local 384-d embeddings for chunk/episode vectors.

Uses a local sentence-transformers model when it is installed (``auto`` tries
``all-MiniLM-L6-v2``, which is 384-d and often already cached). Without it, a
deterministic signed feature-hashing embedding over words and character trigrams
keeps hybrid search working with no extra dependency and no network. Set
``KG_EMBED_BACKEND=hash`` to force the fallback or ``sentence-transformers`` to
require the model.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from collections.abc import Sequence
from functools import lru_cache

DIM = 384
_TOKEN_RE = re.compile(r"[a-z0-9_#]+")


def _hash_embed(text: str) -> list[float]:
    vec = [0.0] * DIM
    tokens = _TOKEN_RE.findall(text.lower())
    features: list[tuple[str, float]] = []
    for tok in tokens:
        features.append(("w:" + tok, 2.0))
        padded = f"<{tok}>"
        for i in range(max(0, len(padded) - 2)):
            features.append(("c:" + padded[i : i + 3], 0.5))
    for token in tokens:
        features.append(("g:" + token[:5], 0.7))
    for feat, weight in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "big") % DIM
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[idx] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0:
        return vec
    return [v / norm for v in vec]


@lru_cache(maxsize=4)
def _load_model(model_name: str):
    try:
        from sentence_transformers import SentenceTransformer  # type: ignore
    except Exception:
        return None
    try:
        return SentenceTransformer(model_name, device="cpu")
    except Exception:
        return None


def _sentence_embed(texts: Sequence[str]) -> list[list[float]] | None:
    model_name = os.environ.get("KG_EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
    model = _load_model(model_name)
    if model is None:
        return None
    encoded = model.encode(
        list(texts), normalize_embeddings=True, show_progress_bar=False, batch_size=32
    )
    vectors = encoded.tolist()
    for vec in vectors:
        if len(vec) != DIM:
            raise ValueError(f"embedding model returned {len(vec)} dims, need {DIM}")
    return vectors


def embed_texts(texts: Sequence[str]) -> list[list[float]]:
    backend = os.environ.get("KG_EMBED_BACKEND", "auto").lower()
    texts = list(texts)
    if not texts:
        return []
    if backend in ("auto", "sentence-transformers", "st"):
        vectors = _sentence_embed(texts)
        if vectors is not None:
            return vectors
        if backend != "auto":
            raise RuntimeError("sentence_transformers is not available")
    return [_hash_embed(t) for t in texts]


def embed_text(text: str) -> list[float]:
    return embed_texts([text])[0]


def active_backend() -> str:
    backend = os.environ.get("KG_EMBED_BACKEND", "auto").lower()
    if backend in ("hash",):
        return "hash"
    if _load_model(os.environ.get("KG_EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2")):
        return "sentence-transformers"
    return "hash"
