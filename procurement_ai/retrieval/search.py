"""Hybrid search: by meaning and by exact words, merged, then judged by a reranker."""

import re
import sqlite3
from dataclasses import dataclass

import numpy as np
from rank_bm25 import BM25Okapi

from .models import embed_query, rerank

CANDIDATES = 30     # taken from each of the two searches
RERANK_LIMIT = 24   # how many merged results the reranker reads
RRF_K = 60          # usual constant for reciprocal rank fusion
MIN_SCORE = -2.0    # reranker score below which we say "not found"; see scripts/evaluate_retrieval.py

# Invoice numbers, contract references and SKUs, e.g. INV-ACM-0016 or IT-TON-26A.
IDENTIFIER = re.compile(r"\b[a-z]{2,3}-[a-z0-9]+-[a-z0-9]+\b", re.IGNORECASE)


@dataclass(frozen=True)
class Hit:
    file: str
    place: str      # "Page" or "Row"
    place_no: int
    text: str
    score: float

    @property
    def citation(self) -> str:
        return f"[{self.file.rsplit('/', 1)[-1]} | {self.place} {self.place_no}]"


def tokenize(text: str) -> list[str]:
    """Keep codes such as INV-FCO-0017 whole, and also add their parts."""
    tokens = []
    for token in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", text.lower()):
        tokens.append(token)
        if "-" in token:
            tokens.extend(token.split("-"))
    return tokens


def find_identifiers(query: str) -> list[str]:
    """Codes named in the question. Requiring a digit leaves out words like 'day-to-day'."""
    return [code.upper() for code in IDENTIFIER.findall(query) if re.search(r"\d", code)]


class HybridSearch:
    """Keeps the index in memory. Create a new one after ingestion."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._rows = db.execute("""
            SELECT c.place, c.place_no, c.text, c.embedding, f.path, d.kind,
                   COALESCE(i.vendor_id, k.vendor_id) AS vendor_id
            FROM chunks c
            JOIN documents d ON d.id = c.document_id
            JOIN v_files f ON f.document_id = c.document_id AND NOT f.is_duplicate
            LEFT JOIN invoices i ON i.document_id = c.document_id
            LEFT JOIN contracts k ON k.document_id = c.document_id
            ORDER BY c.id""").fetchall()
        if not self._rows:
            raise RuntimeError("the search index is empty; run the ingestion first")
        self._vectors = np.vstack([np.frombuffer(r["embedding"], dtype=np.float32) for r in self._rows])
        tokens = [tokenize(r["text"]) for r in self._rows]
        self._token_sets = [set(t) for t in tokens]
        self._bm25 = BM25Okapi(tokens)
        self.vocabulary: set[str] = set().union(*self._token_sets)

    def _allowed(self, query: str, kind: str | None, vendor_id: int | None) -> np.ndarray:
        """Which chunks may be searched. A code named in the question is a rule, not a hint:
        INV-ACM-9999 must not bring up INV-ACM-0008 just because they look alike."""
        codes = {code.lower() for code in find_identifiers(query)}
        return np.array([(not codes or bool(codes & tokens)) and (kind is None or r["kind"] == kind) and (vendor_id is None or r["vendor_id"] == vendor_id)
                         for r, tokens in zip(self._rows, self._token_sets)])

    def dense(self, query: str, allowed: np.ndarray) -> list[int]:
        scores = np.where(allowed, self._vectors @ embed_query(query), -np.inf)
        return [int(i) for i in np.argsort(-scores, kind="stable")[:CANDIDATES] if allowed[i]]

    def lexical(self, query: str, allowed: np.ndarray) -> list[int]:
        scores = np.where(allowed, self._bm25.get_scores(tokenize(query)), 0)
        return [int(i) for i in np.argsort(-scores, kind="stable")[:CANDIDATES] if scores[i] > 0]

    @staticmethod
    def fuse(*rankings: list[int]) -> list[int]:
        """Reciprocal rank fusion: being near the top of either list counts; raw scores do not."""
        points: dict[int, float] = {}
        for ranking in rankings:
            for rank, item in enumerate(ranking, start=1):
                points[item] = points.get(item, 0) + 1 / (RRF_K + rank)
        return sorted(points, key=lambda item: -points[item])

    def search(self, query: str, top_k: int = 5, kind: str | None = None, vendor_id: int | None = None,
               mode: str = "full", min_score: float | None = None) -> list[Hit]:
        """Best matches first; empty when nothing is good enough.

        mode is "full" in normal use. "dense", "lexical" and "fused" exist to measure each part.
        """
        allowed = self._allowed(query, kind, vendor_id)
        if not query.strip() or not allowed.any():
            return []
        if mode == "dense":
            order = self.dense(query, allowed)
        elif mode == "lexical":
            order = self.lexical(query, allowed)
        else:
            order = self.fuse(self.dense(query, allowed), self.lexical(query, allowed))
        scored = [(i, 0.0) for i in order]
        if mode == "full":
            order = order[:RERANK_LIMIT]
            scores = rerank(query, [self._rows[i]["text"] for i in order])
            limit = MIN_SCORE if min_score is None else min_score
            scored = sorted(((i, s) for i, s in zip(order, scores) if s >= limit), key=lambda pair: -pair[1])
        return [Hit(self._rows[i]["path"], self._rows[i]["place"], self._rows[i]["place_no"],
                    self._rows[i]["text"], score) for i, score in scored[:top_k]]
