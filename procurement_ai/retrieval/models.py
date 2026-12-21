"""The two search models. They run from local files only and never contact the internet."""

import os
from functools import lru_cache

os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

import numpy as np

from ..config import EMBEDDING_MODEL, MODELS_DIR, RERANKER_MODEL


@lru_cache(maxsize=1)
def _embedder(local_only: bool = True):
    from fastembed import TextEmbedding

    return TextEmbedding(EMBEDDING_MODEL, cache_dir=str(MODELS_DIR), local_files_only=local_only)


@lru_cache(maxsize=1)
def _reranker(local_only: bool = True):
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    return TextCrossEncoder(RERANKER_MODEL, cache_dir=str(MODELS_DIR), local_files_only=local_only)


def embed_passages(texts: list[str]) -> np.ndarray:
    """One row per text, each of length 1, so a dot product is the cosine similarity."""
    vectors = np.array(list(_embedder().embed(texts, batch_size=32)), dtype=np.float32)
    return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)


def embed_query(text: str) -> np.ndarray:
    vector = np.array(next(iter(_embedder().query_embed(text))), dtype=np.float32)
    return vector / np.linalg.norm(vector)


def rerank(query: str, texts: list[str]) -> list[float]:
    return [float(score) for score in _reranker().rerank(query, texts)]


def download() -> None:
    """The only place that uses the internet. Run once: python -m procurement_ai.retrieval.models"""
    _embedder(local_only=False)
    _reranker(local_only=False)


if __name__ == "__main__":
    download()
    print("Search models are ready.")
