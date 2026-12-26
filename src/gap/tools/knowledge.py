"""Search over support documents that only ever sees the documents the caller may read.

The order matters: filter first, then rank. Ranking everything and dropping hidden
documents afterwards leaks in three ways. A hidden document can push readable ones
out of the top results. Scores computed over the whole collection depend on words in
hidden documents. And "3 results hidden" tells the user the documents exist.

Here the caller's rights decide the collection, and the collection's own statistics
decide the ranking, so a search returns exactly what it would if the hidden
documents had never been loaded.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from importlib import resources

TOKEN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
STOPWORDS = frozenset(
    "a an and are as at be by can do does for from how i in is it may me my of on or our the their there this to "
    "us we what when where which who why with you your".split())
TOP_K = 3


@dataclass(frozen=True)
class Document:
    id: str
    title: str
    classification: str
    region: str  # "ALL" or one region
    text: str

    def citation(self) -> dict:
        return {"id": self.id, "title": self.title, "classification": self.classification,
                "region": self.region, "text": self.text, "source": f"kb://{self.id}"}


def load_documents() -> list[Document]:
    raw = resources.files("gap.tools").joinpath("knowledge.json").read_text()
    return [Document(**d) for d in json.loads(raw)]


def readable(docs: list[Document], classifications: list[str], regions: list[str]) -> list[Document]:
    """The documents a caller may read: a listed classification, and their region or every region.

    Empty lists mean nothing is readable, so a missing obligation fails closed.
    """
    allowed = set(classifications)
    return [d for d in docs if d.classification in allowed
            and ("*" in regions or d.region == "ALL" or d.region in regions)]


def _terms(text: str) -> list[str]:
    return [t for t in TOKEN.findall(text.lower()) if t not in STOPWORDS]


def search(docs: list[Document], query: str, k: int = TOP_K) -> list[Document]:
    """BM25 over ``docs`` only. Pass the readable documents, never the whole collection."""
    query_terms = set(_terms(query))
    if not docs or not query_terms:
        return []
    # The title counts twice: it is the best short summary a support document has.
    bags = [Counter(_terms(f"{d.title} {d.title} {d.text}")) for d in docs]
    avg_len = sum(sum(b.values()) for b in bags) / len(bags)
    df = Counter(t for b in bags for t in b)
    n, k1, b = len(docs), 1.2, 0.75

    def score(bag: Counter) -> float:
        length = sum(bag.values())
        total = 0.0
        for t in query_terms & bag.keys():
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            total += idf * bag[t] * (k1 + 1) / (bag[t] + k1 * (1 - b + b * length / avg_len))
        return total

    scored = sorted(((score(bag), d.id, d) for bag, d in zip(bags, docs, strict=True)),
                    key=lambda x: (-x[0], x[1]))
    return [d for s, _, d in scored[:k] if s > 0]
