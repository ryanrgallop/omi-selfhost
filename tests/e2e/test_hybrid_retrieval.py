"""Unit tests for stopword filtering in hybrid BM25/RRF memory retrieval."""

from __future__ import annotations

import sys
from pathlib import Path

E2E_DIR = Path(__file__).resolve().parent
if str(E2E_DIR) not in sys.path:
    sys.path.insert(0, str(E2E_DIR))
if Path("/app/utils/retrieval/hybrid.py").is_file() and "/app" not in sys.path:
    sys.path.insert(0, "/app")

import pytest  # noqa: E402
import mock_llm  # noqa: E402

hybrid = pytest.importorskip("utils.retrieval.hybrid")
bm25_scores = hybrid.bm25_scores
rrf_rerank = hybrid.rrf_rerank


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def test_bm25_ignores_stopwords_for_mixed_queries():
    docs = [
        "My favorite hiking trail is Torrey Pines.",
        "I play pickleball every Tuesday night.",
        "Scheduled to pick up a cake from the bakery and follow up with the dentist.",
        "I need to drop off the parcel at the post office and to check on the reservation.",
    ]
    assert bm25_scores("where do I like to hike", docs) == [0.0, 0.0, 0.0, 0.0]


def test_bm25_stopword_only_query_falls_back_to_full_tokens():
    docs = [
        "To be or not to be, that is the question.",
        "My favorite hiking trail is Torrey Pines.",
    ]
    scores = bm25_scores("to be or not to be", docs)
    assert scores[0] > 0.0
    assert scores[0] > scores[1]


def test_bm25_stopword_only_docs_and_empty_inputs():
    assert bm25_scores("hike", []) == []
    assert bm25_scores("", ["My favorite hiking trail is Torrey Pines."]) == [0.0]
    assert bm25_scores("hike", ["it is what it is", "to be or not to be"]) == [0.0, 0.0]


def test_bm25_preserves_content_keyword_match_with_stopwords_in_query():
    docs = [
        "What is my favorite trail in the city?",
        "My sister Emma lives in Portland and works as a nurse.",
        "The user phone number is 415 555 1234.",
    ]
    scores = bm25_scores("what is my phone number", docs)
    assert scores[2] > 0.0
    assert scores[0] == 0.0
    assert scores[1] == 0.0


def test_rrf_rerank_prevents_stopword_tie_inversion_with_mock_embeddings():
    memories = [
        {"id": "nurse", "content": "My sister Emma lives in Portland and works as a nurse."},
        {"id": "pickleball", "content": "I play pickleball every Tuesday night."},
        {"id": "torrey", "content": "My favorite hiking trail is Torrey Pines."},
        {"id": "bakery", "content": "Scheduled to pick up a cake from the bakery and follow up with the dentist."},
        {"id": "parcel", "content": "I need to drop off the parcel at the post office and to check on the reservation."},
    ]
    mem_vecs = {m["id"]: mock_llm.embed_text(m["content"], dims=768) for m in memories}

    for query, want in [
        ("What is Emma's job?", "nurse"),
        ("what sport do I play", "pickleball"),
        ("where do I like to hike", "torrey"),
    ]:
        qv = mock_llm.embed_text(query, dims=768)
        vector_ordered = sorted(memories, key=lambda m: _cosine(qv, mem_vecs[m["id"]]), reverse=True)
        reranked = rrf_rerank(query, vector_ordered, limit=3)
        assert reranked[0]["id"] == want, (
            f"query={query!r} ranked {reranked[0]['id']!r} instead of {want!r}: "
            f"{[(r['id'], r['_bm25'], r['_hybrid_score']) for r in reranked]}"
        )


def test_rrf_rerank_keyword_lift_still_works_on_stopword_heavy_query():
    candidates = [
        {"id": "a", "content": "I like to hike at Torrey Pines every weekend."},
        {"id": "b", "content": "I need to go to the store for my sister."},
        {"id": "c", "content": "Emergency contact phone number is 555 0199."},
    ]
    out = rrf_rerank("what is my phone number", candidates, limit=3)
    ids = [o["id"] for o in out]
    assert ids.index("c") < ids.index("b")
    assert out[ids.index("c")]["_bm25"] > 0.0
    assert out[ids.index("a")]["_bm25"] == 0.0
    assert out[ids.index("b")]["_bm25"] == 0.0
