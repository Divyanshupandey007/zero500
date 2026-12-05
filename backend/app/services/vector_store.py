from __future__ import annotations

import logging
import os
import re
from typing import Any

import psycopg
from google import genai
from google.genai import types
from pgvector.psycopg import register_vector

from app.config import settings
from app.data.chunking import chunk_text
from app.llm.base import call_with_retry

logger = logging.getLogger("zero500.vector_store")


def reciprocal_rank_fusion(
    dense_results: list[dict[str, Any]],
    lexical_results: list[dict[str, Any]],
    *,
    rrf_k: int = 60,
    dense_weight: float = 0.65,
    lexical_weight: float = 0.35,
    limit: int = 3,
    min_similarity: float | None = None,
) -> list[dict[str, Any]]:
    """Fuse dense vector and lexical full-text rankings with Reciprocal Rank Fusion.

    Results are deduplicated by document ``title`` so multiple chunks from the
    same runbook collapse to the highest-scoring chunk. If ``min_similarity``
    is provided, documents whose dense cosine similarity is below the threshold
    and that have no lexical hit are filtered out to prevent out-of-KB noise.
    """
    fused_by_title: dict[str, dict[str, Any]] = {}

    def _upsert(doc: dict[str, Any], rank: int, weight: float, source: str) -> None:
        title = doc["title"]
        rrf_contrib = weight / (rrf_k + rank)
        existing = fused_by_title.get(title)
        if existing is None:
            entry = dict(doc)
            entry["rrf_score"] = rrf_contrib
            entry["dense_similarity"] = (
                float(doc.get("similarity_score", 0.0)) if source == "dense" else 0.0
            )
            entry["lexical_score"] = (
                float(doc.get("lexical_score", 0.0)) if source == "lexical" else 0.0
            )
            entry["retrieval_sources"] = [source]
            fused_by_title[title] = entry
        else:
            existing["rrf_score"] += rrf_contrib
            if source not in existing["retrieval_sources"]:
                existing["retrieval_sources"].append(source)
            if source == "dense":
                sim = float(doc.get("similarity_score", 0.0))
                if sim > existing["dense_similarity"]:
                    existing["dense_similarity"] = sim
                    existing["similarity_score"] = round(sim, 3)
                    existing["content"] = doc.get("content", existing["content"])
                    existing["id"] = doc.get("id", existing["id"])
            elif source == "lexical":
                lex = float(doc.get("lexical_score", 0.0))
                if lex > existing["lexical_score"]:
                    existing["lexical_score"] = lex
                if existing.get("similarity_score", 0.0) == 0.0:
                    existing["similarity_score"] = round(
                        float(doc.get("similarity_score", 0.0)), 3
                    )

    for rank, doc in enumerate(dense_results, start=1):
        _upsert(doc, rank, dense_weight, "dense")

    for rank, doc in enumerate(lexical_results, start=1):
        _upsert(doc, rank, lexical_weight, "lexical")

    candidates = list(fused_by_title.values())
    if min_similarity is not None:
        filtered: list[dict[str, Any]] = []
        for item in candidates:
            dense_sim = float(
                item.get("dense_similarity", item.get("similarity_score", 0.0))
            )
            if dense_sim >= min_similarity:
                filtered.append(item)
        candidates = filtered

    candidates.sort(
        key=lambda item: (item["rrf_score"], item.get("dense_similarity", 0.0)),
        reverse=True,
    )

    output: list[dict[str, Any]] = []
    for item in candidates[:limit]:
        item["rrf_score"] = round(float(item["rrf_score"]), 5)
        sim = float(item.get("dense_similarity", item.get("similarity_score", 0.0)))
        item["similarity_score"] = round(max(0.0, min(1.0, sim)), 3)
        output.append(item)
    return output


class VectorStore:
    def __init__(self) -> None:
        self._gemini_client: genai.Client | None = None
        self._nvidia_client: Any = None

    @property
    def gemini_client(self) -> genai.Client:
        if self._gemini_client is None:
            api_key = (
                settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY", "")
            ).strip()
            if not api_key:
                raise ValueError("GEMINI_API_KEY is not set in backend/.env")
            self._gemini_client = genai.Client(api_key=api_key)
        return self._gemini_client

    @gemini_client.setter
    def gemini_client(self, client: genai.Client | None) -> None:
        self._gemini_client = client

    @property
    def nvidia_client(self) -> Any:
        if self._nvidia_client is None:
            api_key = (
                settings.NVIDIA_API_KEY or os.environ.get("NVIDIA_API_KEY", "")
            ).strip()
            if not api_key:
                raise ValueError("NVIDIA_API_KEY is not set in backend/.env")
            from openai import OpenAI

            self._nvidia_client = OpenAI(
                base_url=settings.NVIDIA_BASE_URL.rstrip("/"),
                api_key=api_key,
                timeout=settings.NVIDIA_TIMEOUT_SECONDS,
            )
        return self._nvidia_client

    @nvidia_client.setter
    def nvidia_client(self, client: Any) -> None:
        self._nvidia_client = client

    def get_connection(self):
        """Open a PostgreSQL connection and register the pgvector type handler."""
        if not settings.DATABASE_URL:
            raise ValueError("DATABASE_URL is not set in backend/.env")
        conn = psycopg.connect(settings.DATABASE_URL)
        register_vector(conn)
        return conn

    def get_embedding(self, text: str, *, input_type: str = "query") -> list[float]:
        """Generate an embedding vector using the configured embedding provider."""
        provider = settings.resolve_embedding_provider()
        if provider == "nvidia":
            model = settings.resolve_embedding_model("nvidia")
            response = call_with_retry(
                lambda: self.nvidia_client.embeddings.create(
                    model=model,
                    input=[text],
                    encoding_format="float",
                    extra_body={"input_type": input_type, "truncate": "END"},
                ),
                provider_name="NVIDIA NIM Embeddings",
            )
            vector = list(response.data[0].embedding)
            if len(vector) != settings.EMBEDDING_DIMENSIONS:
                raise ValueError(
                    f"Embedding dimension mismatch: model '{model}' returned {len(vector)} dims "
                    f"but EMBEDDING_DIMENSIONS={settings.EMBEDDING_DIMENSIONS}. "
                    f"Set EMBEDDING_DIMENSIONS={len(vector)} in backend/.env and run "
                    "`python -m app.data.seed_runbooks --reseed`."
                )
            return vector

        model = settings.resolve_embedding_model("gemini")
        response = call_with_retry(
            lambda: self.gemini_client.models.embed_content(
                model=model,
                contents=text,
                config=types.EmbedContentConfig(
                    output_dimensionality=settings.EMBEDDING_DIMENSIONS
                ),
            ),
            provider_name="Gemini Embeddings",
        )
        return list(response.embeddings[0].values)

    def add_runbook(
        self,
        title: str,
        service: str,
        doc_type: str,
        content: str,
        *,
        chunk_size: int | None = None,
        overlap: int | None = None,
    ) -> int:
        """Chunk, embed, and persist a runbook or post-mortem into ``runbooks``.

        Returns the database ID of the first stored chunk.
        """
        effective_chunk_size = chunk_size or settings.CHUNK_SIZE
        effective_overlap = overlap if overlap is not None else settings.CHUNK_OVERLAP
        chunks = chunk_text(
            content, chunk_size=effective_chunk_size, overlap=effective_overlap
        )
        if not chunks:
            chunks = [content]

        first_id: int | None = None
        with self.get_connection() as conn, conn.cursor() as cur:
            for idx, chunk in enumerate(chunks):
                embedding = self.get_embedding(
                    f"{title}\nService: {service}\n{chunk}",
                    input_type="passage",
                )
                cur.execute(
                    """
                    INSERT INTO runbooks(title, service, doc_type, content, chunk_index, embedding)
                    VALUES(%s, %s, %s, %s, %s, %s)
                    RETURNING id;
                    """,
                    (title, service, doc_type, chunk, idx, embedding),
                )
                row_id = cur.fetchone()[0]
                if first_id is None:
                    first_id = row_id
            conn.commit()
        return int(first_id) if first_id is not None else 0

    def init_db(self, *, recreate_runbooks_if_dim_mismatch: bool = False) -> None:
        """Initialize tables, pgvector extension, and hybrid search indexes."""
        dims = int(settings.EMBEDDING_DIMENSIONS)
        if dims <= 0 or dims > 4096:
            raise ValueError(f"Invalid EMBEDDING_DIMENSIONS: {dims}")

        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")

            if recreate_runbooks_if_dim_mismatch:
                cur.execute(
                    """
                    SELECT format_type(a.atttypid, a.atttypmod)
                    FROM pg_attribute a
                    JOIN pg_class c ON a.attrelid = c.oid
                    WHERE c.relname = 'runbooks' AND a.attname = 'embedding' AND NOT a.attisdropped;
                    """
                )
                row = cur.fetchone()
                expected_type = f"vector({dims})"
                if row and row[0] != expected_type:
                    logger.info(
                        "Recreating runbooks table for embedding dimension change (%s -> %s)",
                        row[0],
                        expected_type,
                    )
                    cur.execute("DROP TABLE IF EXISTS runbooks;")

            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS runbooks(
                    id SERIAL PRIMARY KEY,
                    title VARCHAR(255) NOT NULL,
                    service VARCHAR(100) NOT NULL,
                    doc_type VARCHAR(50) NOT NULL,
                    content TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL DEFAULT 0,
                    embedding vector({dims})
                );
                """
            )
            cur.execute(
                """
                ALTER TABLE runbooks
                ADD COLUMN IF NOT EXISTS chunk_index INTEGER NOT NULL DEFAULT 0;
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_runbooks_fts
                ON runbooks
                USING GIN (to_tsvector('english', title || ' ' || service || ' ' || content));
                """
            )
            try:
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_runbooks_embedding_hnsw
                    ON runbooks
                    USING hnsw (embedding vector_cosine_ops);
                    """
                )
            except Exception as exc:
                logger.warning("Skipping HNSW index creation: %s", exc)

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS incidents(
                    id VARCHAR(50) PRIMARY KEY,
                    title VARCHAR(255) NOT NULL,
                    service VARCHAR(100) NOT NULL,
                    severity VARCHAR(20) NOT NULL,
                    status VARCHAR(50) NOT NULL,
                    description TEXT NOT NULL,
                    metrics_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS incident_logs(
                    id SERIAL PRIMARY KEY,
                    incident_id VARCHAR(50) REFERENCES incidents(id) ON DELETE CASCADE,
                    timestamp TIMESTAMPTZ NOT NULL,
                    level VARCHAR(20) NOT NULL,
                    service VARCHAR(100) NOT NULL,
                    message TEXT NOT NULL,
                    metadata JSONB DEFAULT '{}'::jsonb
                );
                """
            )
            conn.commit()

    def search_similar_docs(
        self, query_text: str, limit: int = 2
    ) -> list[dict[str, Any]]:
        """Perform dense cosine-similarity search using pgvector (``<=>`` operator)."""
        query_vector = self.get_embedding(query_text)
        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id,title,service,doc_type,content,
                1 - (embedding <=> %s::vector) AS similarity_score
                FROM runbooks
                ORDER BY embedding <=> %s::vector ASC
                LIMIT %s;
                """,
                (query_vector, query_vector, limit),
            )
            rows = cur.fetchall()
            results = []
            for row in rows:
                results.append(
                    {
                        "id": row[0],
                        "title": row[1],
                        "service": row[2],
                        "doc_type": row[3],
                        "content": row[4],
                        "similarity_score": round(float(row[5]), 3),
                    }
                )
            return results

    def search_lexical_docs(
        self, query_text: str, limit: int = 6
    ) -> list[dict[str, Any]]:
        """Perform PostgreSQL full-text search (``ts_rank_cd``) using OR-joined salient terms."""
        stopwords = {
            "the", "and", "for", "are", "was", "not", "with", "from", "that", "this",
            "after", "into", "over", "under", "error", "errors", "warn", "info", "fatal",
            "service", "failed", "in", "on", "to", "of", "at", "by", "is", "it", "as",
            "or", "an", "be", "no", "all", "has", "have", "been", "were",
        }
        tokens = [
            t
            for t in dict.fromkeys(re.findall(r"[a-z0-9]{2,}", query_text.lower()))
            if t not in stopwords and not t.isdigit()
        ][:24]
        if not tokens:
            return []
        or_query = " OR ".join(tokens)

        with self.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, title, service, doc_type, content,
                       ts_rank_cd(
                           to_tsvector('english', title || ' ' || service || ' ' || content),
                           websearch_to_tsquery('english', %s)
                       ) AS lexical_score
                FROM runbooks
                WHERE to_tsvector('english', title || ' ' || service || ' ' || content)
                      @@ websearch_to_tsquery('english', %s)
                ORDER BY lexical_score DESC
                LIMIT %s;
                """,
                (or_query, or_query, limit),
            )
            rows = cur.fetchall()
            return [
                {
                    "id": row[0],
                    "title": row[1],
                    "service": row[2],
                    "doc_type": row[3],
                    "content": row[4],
                    "similarity_score": 0.0,
                    "lexical_score": round(float(row[5]), 4),
                }
                for row in rows
            ]

    def search_hybrid_docs(
        self,
        query_text: str,
        limit: int = 3,
        *,
        candidate_multiplier: int = 3,
        min_similarity: float | None = None,
        dense_weight: float = 0.65,
        lexical_weight: float = 0.35,
    ) -> list[dict[str, Any]]:
        """Hybrid dense + lexical retrieval merged via Reciprocal Rank Fusion (RRF)."""
        candidate_limit = max(limit * candidate_multiplier, limit)
        dense_results = self.search_similar_docs(query_text, limit=candidate_limit)
        try:
            lexical_results = self.search_lexical_docs(query_text, limit=candidate_limit)
        except Exception as exc:
            logger.warning(
                "Lexical search unavailable, falling back to dense-only: %s", exc
            )
            lexical_results = []

        return reciprocal_rank_fusion(
            dense_results,
            lexical_results,
            dense_weight=dense_weight,
            lexical_weight=lexical_weight,
            limit=limit,
            min_similarity=min_similarity,
        )


vector_store = VectorStore()
