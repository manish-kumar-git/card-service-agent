"""Hybrid retrieval over policy sections: BM25 + local embeddings, fused by rank.

Retrieval works on sections so a bullet keeps its neighbours. Citation works
on the sentences inside the sections that come back.

Reciprocal rank fusion gives rank-based scores with no absolute meaning, so
nothing here decides "the corpus does not cover this". That decision is the
model's, checked by the eval set.
"""
import re
import sys
from pathlib import Path

import numpy as np
from rank_bm25 import BM25Okapi

EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
RRF_K = 60
CACHE_DIR = Path(__file__).resolve().parent.parent / ".cache" / "fastembed"
_DOC_REF = re.compile(r"POL-[A-Z]+-\d+")


def tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def local_embedder():
    """Embeddings computed on this machine, so the corpus goes to one outside service, not two."""
    try:
        from fastembed import TextEmbedding

        # A fixed cache folder: the default is a temp folder, which is re-downloaded after a clean-up.
        model = TextEmbedding(EMBEDDING_MODEL, cache_dir=str(CACHE_DIR))
        return lambda texts: np.array(list(model.embed(texts)))
    except Exception as error:  # no network for the first download, or no wheel
        print(f"warning: embeddings unavailable ({error}); retrieval falls back to BM25 only", file=sys.stderr)
        return None


def _ranks(scores) -> dict[int, int]:
    order = sorted(range(len(scores)), key=lambda i: -scores[i])
    return {index: rank for rank, index in enumerate(order, start=1)}


class Retriever:
    def __init__(self, sections, embed="local"):
        self.sections = sections
        self.bm25 = BM25Okapi([tokens(s.search_text) for s in sections])
        self.embed = local_embedder() if embed == "local" else embed
        self.vectors = None
        if self.embed:
            vectors = self.embed([s.search_text for s in sections])
            self.vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    @property
    def modes(self) -> list[str]:
        """The retrieval modes available: BM25 always; dense and hybrid when embeddings loaded."""
        return ["bm25"] + (["dense", "hybrid"] if self.vectors is not None else [])

    def search(self, query: str, product: str | None = None, k: int = 4, mode: str = "hybrid", expand: bool = True):
        """Sections from the top-k documents, plus any document those sections refer to.

        k counts documents, not sections: POL-CRD-001 has four sections and would
        otherwise fill the whole result. Sections about a product the customer
        does not hold are dropped.
        """
        rankings = []
        if mode in ("hybrid", "bm25"):
            rankings.append(_ranks(self.bm25.get_scores(tokens(query))))
        if mode in ("hybrid", "dense") and self.vectors is not None:
            vector = self.embed([query])[0]
            rankings.append(_ranks(self.vectors @ (vector / np.linalg.norm(vector))))
        if not rankings:
            raise RuntimeError(f"retrieval mode {mode!r} is not available")

        fused = {i: sum(1 / (RRF_K + ranking[i]) for ranking in rankings) for i in range(len(self.sections))}
        ordered = sorted(fused, key=lambda i: -fused[i])
        allowed = [self.sections[i] for i in ordered
                   if not self.sections[i].products or product in self.sections[i].products]
        chosen, docs = [], []
        for section in allowed:
            if section.doc_id not in docs:
                if len(docs) == k:
                    break
                docs.append(section.doc_id)
            chosen.append(section)
        if expand:
            # "See POL-GOV-009": follow a cross-reference one hop.
            referred = {ref for section in chosen for ref in _DOC_REF.findall(section.search_text)} - set(docs)
            chosen += [section for section in allowed if section.doc_id in referred]
        return chosen

