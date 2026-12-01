"""Hybrid search over the passages: exact references + BM25 keywords + embeddings, fused by rank.

Keywords find identifiers such as SELF_SERVICE_REFUND_MAX; embeddings find the same idea in other
words. Reciprocal-rank fusion combines them without having to make their scores comparable. With
about 100 passages an exact vector scan takes microseconds, so there is no vector database.
"""

import math
import os
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from typing import Protocol

from lh.core.settings import get_settings

from .documents import Passage

_RRF = 60  # the usual constant: how slowly a lower rank loses weight


class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class LocalEmbedder:
    """A small open model that runs on this computer (downloaded once, about 65 MB)."""

    def __init__(self, model: str = "BAAI/bge-small-en-v1.5"):
        # the model is public: never send a Hugging Face token that happens to be stored on this machine
        os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
        from fastembed import TextEmbedding

        self.model = TextEmbedding(model, cache_dir=str(get_settings().runs_dir / "models"))

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [vector.tolist() for vector in self.model.embed(list(texts))]


@lru_cache
def local_embedder() -> LocalEmbedder:
    return LocalEmbedder()


@dataclass(frozen=True)
class Hit:
    passage: Passage
    score: float
    found_by: tuple[str, ...]  # reference | keywords | meaning


class HybridSearch:
    def __init__(self, passages: Iterable[Passage], embedder: Embedder | None = None):
        self.passages = list(passages)
        self.embedder = embedder
        texts = [f"{p.document.title}. {p.text}" for p in self.passages]
        self.bm25 = _BM25([_tokens(t) for t in texts])
        self.vectors = [_unit(v) for v in embedder.embed(texts)] if embedder else []

    def search(
        self,
        query: str,
        k: int = 8,
        doc_types: Iterable[str] | None = None,
        order_date: date | None = None,
    ) -> list[Hit]:
        """The best k passages. `order_date` drops policy versions that do not cover that order."""
        allowed = [
            i
            for i, p in enumerate(self.passages)
            if (doc_types is None or p.document.doc_type in set(doc_types)) and _covers(p, order_date)
        ]
        scores: dict[int, float] = dict.fromkeys(allowed, 0.0)
        found: dict[int, list[str]] = {i: [] for i in allowed}

        wanted = {f"{d}§{s}" for d, s in re.findall(r"([A-Z][A-Z0-9-]+) ?§ ?(\d+(?:\.\d+)*)", query)}
        for i in allowed:
            if self.passages[i].ref in wanted:
                scores[i] += 1.0  # asked for by name: always first
                found[i].append("reference")

        rankings = [("keywords", self.bm25.scores(_tokens(query)))]
        if self.embedder:
            vector = _unit(self.embedder.embed([query])[0])
            rankings.append(("meaning", [sum(map(float.__mul__, vector, v)) for v in self.vectors]))
        for name, values in rankings:
            ranked = sorted((i for i in allowed if values[i] > 0), key=lambda i: -values[i])
            for rank, i in enumerate(ranked[: 3 * k], start=1):
                scores[i] += 1 / (_RRF + rank)
                found[i].append(name)
        best = sorted((i for i in allowed if scores[i] > 0), key=lambda i: (-scores[i], i))[:k]
        return [Hit(self.passages[i], scores[i], tuple(found[i])) for i in best]


def _covers(passage: Passage, order_date: date | None) -> bool:
    document = passage.document
    if order_date is None or document.orders_from is None:
        return True
    return document.orders_from <= order_date <= (document.orders_to or date.max)


def _unit(vector: Sequence[float]) -> list[float]:
    length = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [float(x) / length for x in vector]


def _tokens(text: str) -> list[str]:
    text = re.sub(r"(?<=\d),(?=\d)", "", text.lower())  # 10,000 -> 10000
    text = re.sub(r"(\d+)\.00\b", r"\1", text)  # 10000.00 -> 10000
    words = re.findall(r"[a-z0-9_]+", text)
    parts = [part for word in words if "_" in word for part in word.split("_")]
    return [w.removesuffix("s") if len(w) > 3 else w for w in (*words, *parts)]


class _BM25:
    """Okapi BM25 (k1 = 1.5, b = 0.75), with the variant of idf that never goes negative."""

    def __init__(self, documents: list[list[str]]):
        self.counts = [Counter(d) for d in documents]
        self.lengths = [len(d) for d in documents]
        self.average = sum(self.lengths) / max(len(documents), 1) or 1.0
        appears_in = Counter(term for counts in self.counts for term in counts)
        n = len(documents)
        self.idf = {term: math.log(1 + (n - df + 0.5) / (df + 0.5)) for term, df in appears_in.items()}

    def scores(self, query: list[str]) -> list[float]:
        result = []
        for counts, length in zip(self.counts, self.lengths, strict=True):
            norm = 1.5 * (0.25 + 0.75 * length / self.average)
            result.append(
                sum(self.idf[t] * counts[t] * 2.5 / (counts[t] + norm) for t in set(query) if t in counts)
            )
        return result
