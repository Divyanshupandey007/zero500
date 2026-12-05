"""Unit tests for chunked indexing, Reciprocal Rank Fusion, and hybrid search."""

from typing import Any
from unittest.mock import MagicMock

import pytest

from app.services.vector_store import VectorStore, reciprocal_rank_fusion


def _make_store(mocker: Any) -> tuple[VectorStore, MagicMock]:
    store = VectorStore.__new__(VectorStore)
    store._gemini_client = MagicMock()
    mocker.patch.object(store, "get_embedding", return_value=[0.1, 0.2, 0.3])

    cursor = MagicMock()
    cursor.fetchall.return_value = []
    cursor.fetchone.side_effect = [(101,), (102,), (103,)]
    conn = MagicMock()
    conn.cursor.return_value = cursor
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = False
    mocker.patch.object(store, "get_connection", return_value=conn)
    return store, cursor


def test_reciprocal_rank_fusion_combines_dense_and_lexical_and_deduplicates() -> None:
    dense = [
        {"id": 1, "title": "Runbook: A", "doc_type": "RUNBOOK", "content": "chunk 0", "similarity_score": 0.80},
        {"id": 2, "title": "Runbook: A", "doc_type": "RUNBOOK", "content": "chunk 1", "similarity_score": 0.72},
        {"id": 3, "title": "Runbook: B", "doc_type": "RUNBOOK", "content": "content B", "similarity_score": 0.78},
    ]
    lexical = [
        {"id": 3, "title": "Runbook: B", "doc_type": "RUNBOOK", "content": "content B", "similarity_score": 0.0, "lexical_score": 0.45},
    ]

    fused = reciprocal_rank_fusion(dense, lexical, limit=3)
    # Runbook A appeared twice in dense chunks -> deduplicated to 1 entry
    titles = [d["title"] for d in fused]
    assert len(titles) == 2
    assert set(titles) == {"Runbook: A", "Runbook: B"}
    # Runbook B has both dense and lexical hits
    b_doc = next(d for d in fused if d["title"] == "Runbook: B")
    assert set(b_doc["retrieval_sources"]) == {"dense", "lexical"}


def test_reciprocal_rank_fusion_filters_out_of_kb_below_threshold() -> None:
    dense = [
        {"id": 1, "title": "Unrelated Runbook", "doc_type": "RUNBOOK", "content": "...", "similarity_score": 0.28},
    ]
    fused = reciprocal_rank_fusion(dense, [], limit=3, min_similarity=0.45)
    assert fused == []


def test_add_runbook_chunks_long_content_and_persists_chunk_index(mocker: Any) -> None:
    store, cursor = _make_store(mocker)
    long_content = "A" * 850  # With chunk_size=500, overlap=50 -> 2 chunks

    first_id = store.add_runbook(
        title="Long Runbook",
        service="checkout-service",
        doc_type="RUNBOOK",
        content=long_content,
        chunk_size=500,
        overlap=50,
    )

    assert first_id == 101
    assert cursor.execute.call_count == 2
    first_params = cursor.execute.call_args_list[0].args[1]
    second_params = cursor.execute.call_args_list[1].args[1]
    assert first_params[4] == 0  # chunk_index 0
    assert second_params[4] == 1  # chunk_index 1
    assert store.get_embedding.call_count == 2


def test_search_hybrid_docs_falls_back_gracefully_if_lexical_fails(mocker: Any) -> None:
    store, _ = _make_store(mocker)
    mocker.patch.object(
        store,
        "search_similar_docs",
        return_value=[
            {"id": 1, "title": "Runbook: CoreDNS", "doc_type": "RUNBOOK", "content": "UDP 53", "similarity_score": 0.85}
        ],
    )
    mocker.patch.object(
        store,
        "search_lexical_docs",
        side_effect=RuntimeError("tsvector index unavailable"),
    )

    results = store.search_hybrid_docs("dns timeout", limit=2, min_similarity=0.4)
    assert len(results) == 1
    assert results[0]["title"] == "Runbook: CoreDNS"


def test_init_db_rejects_invalid_embedding_dimensions(mocker: Any, monkeypatch: Any) -> None:
    store, _ = _make_store(mocker)
    from app import config

    monkeypatch.setattr(config.settings, "EMBEDDING_DIMENSIONS", 0)
    with pytest.raises(ValueError, match="Invalid EMBEDDING_DIMENSIONS"):
        store.init_db()
