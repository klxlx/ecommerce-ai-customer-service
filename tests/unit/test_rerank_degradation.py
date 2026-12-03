"""Rerank failure handling: degrade to vector order instead of failing."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.errors import ProviderTimeoutError
from app.core.metrics import MetricsRegistry
from app.rag import retriever
from app.rag.rerank import RerankHit
from app.rag.retriever import Providers, retrieve_parent_context

RECALL_COUNT = 6
RERANK_K = 5


class _Embeddings:
    async def embed_query(self, text: str) -> list[float]:
        return [0.0, 0.0, 0.0]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 0.0, 0.0] for _ in texts]


class _ExplodingReranker:
    async def rerank(self, query, documents, top_n):
        raise RuntimeError("rerank backend down")


class _TimeoutReranker:
    async def rerank(self, query, documents, top_n):
        raise ProviderTimeoutError("rerank", "attempt timed out")


class _EmptyReranker:
    async def rerank(self, query, documents, top_n):
        return []


class _ShortReranker:
    """Returns three hits in reverse order: a partial, unusable rerank."""

    def __init__(self) -> None:
        self.calls = 0

    async def rerank(self, query, documents, top_n):
        self.calls += 1
        return [
            RerankHit(index=4, score=0.99, document=documents[4]),
            RerankHit(index=3, score=0.98, document=documents[3]),
            RerankHit(index=2, score=0.97, document=documents[2]),
        ]


class _OrderedReranker:
    def __init__(self, order: list[int]) -> None:
        self.order = order

    async def rerank(self, query, documents, top_n):
        return [
            RerankHit(
                index=index,
                score=1.0 - rank / (len(self.order) + 1),
                document=documents[index],
            )
            for rank, index in enumerate(self.order[:top_n])
        ]


class _ExplodingEmbeddings(_Embeddings):
    async def embed_query(self, text: str) -> list[float]:
        raise RuntimeError("embedding backend down")


def _world(count: int = RECALL_COUNT):
    chunks = [
        SimpleNamespace(id=i + 1, parent_id=100 + i, content=f"子块{i + 1}")
        for i in range(count)
    ]
    parents = {
        100 + i: SimpleNamespace(
            id=100 + i,
            source_id=10 + i,
            content=f"父块{i + 1}完整内容",
            document_version_id=None,
            page_start=1,
            page_end=1,
            section_path="章节",
        )
        for i in range(count)
    }
    sources = {
        10 + i: SimpleNamespace(
            id=10 + i,
            name=f"资料{i + 1}",
            source_uri=f"p/{i + 1}.md",
            kb_type="policy",
        )
        for i in range(count)
    }
    recalled = [(chunk, 0.90 - i * 0.01) for i, chunk in enumerate(chunks)]
    return chunks, parents, sources, recalled


def _install_repos(monkeypatch, recalled, parents, sources) -> None:
    async def vector_recall(session, vector, kb_type, k):
        return recalled[:k]

    async def keyword_recall(session, query, kb_type, k):
        return recalled[:3]

    async def get_parents_by_ids(session, ids):
        return {pid: parents[pid] for pid in ids if pid in parents}

    async def get_sources_by_ids(session, ids):
        return {sid: sources[sid] for sid in ids if sid in sources}

    async def get_versions_by_ids(session, ids):
        return {}

    monkeypatch.setattr(retriever.rag_repo, "vector_recall", vector_recall)
    monkeypatch.setattr(retriever.rag_repo, "keyword_recall", keyword_recall)
    monkeypatch.setattr(retriever.rag_repo, "get_parents_by_ids", get_parents_by_ids)
    monkeypatch.setattr(retriever.rag_repo, "get_sources_by_ids", get_sources_by_ids)
    monkeypatch.setattr(retriever.rag_repo, "get_versions_by_ids", get_versions_by_ids)


def _providers(rerank, metrics: MetricsRegistry | None = None) -> Providers:
    return Providers(embeddings=_Embeddings(), rerank=rerank, metrics=metrics)


async def _run(monkeypatch, rerank, *, metrics=None, embeddings=None):
    chunks, parents, sources, recalled = _world()
    _install_repos(monkeypatch, recalled, parents, sources)
    providers = Providers(
        embeddings=embeddings or _Embeddings(), rerank=rerank, metrics=metrics
    )
    result = await retrieve_parent_context(
        None, "退货规则是什么", "policy", providers, recall_k=12, rerank_k=RERANK_K
    )
    return result, chunks


def _degraded_counts(metrics: MetricsRegistry) -> dict:
    return metrics.snapshot()["counters"].get(retriever.RERANK_DEGRADED_METRIC, {})


@pytest.mark.anyio
async def test_rerank_exception_degrades_to_vector_only(monkeypatch):
    metrics = MetricsRegistry()
    records: list[str] = []
    monkeypatch.setattr(
        retriever.logger,
        "warning",
        lambda message, *args, **kwargs: records.append(message % args),
    )

    result, _ = await _run(monkeypatch, _ExplodingReranker(), metrics=metrics)

    assert result.retrieval_mode == "vector_only"
    assert result.degraded_reason == "exception"
    assert len(result.parent_ids) == 5
    assert _degraded_counts(metrics)["reason=exception"] == 1
    assert len(records) == 1
    assert "reason=exception" in records[0]
    assert "recalled=6" in records[0]
    assert "退货规则是什么" not in records[0]


@pytest.mark.anyio
async def test_rerank_timeout_degrades_to_vector_only(monkeypatch):
    metrics = MetricsRegistry()
    result, _ = await _run(monkeypatch, _TimeoutReranker(), metrics=metrics)

    assert result.retrieval_mode == "vector_only"
    assert result.degraded_reason == "timeout"
    assert len(result.parent_ids) == 5
    assert _degraded_counts(metrics)["reason=timeout"] == 1


@pytest.mark.anyio
async def test_rerank_empty_response_degrades_to_vector_only(monkeypatch):
    metrics = MetricsRegistry()
    result, _ = await _run(monkeypatch, _EmptyReranker(), metrics=metrics)

    assert result.retrieval_mode == "vector_only"
    assert result.degraded_reason == "empty"
    assert len(result.parent_ids) == 5
    assert _degraded_counts(metrics)["reason=empty"] == 1


@pytest.mark.anyio
async def test_short_rerank_degrades_in_vector_order_without_mixing(monkeypatch):
    metrics = MetricsRegistry()
    reranker = _ShortReranker()
    result, _ = await _run(monkeypatch, reranker, metrics=metrics)

    assert reranker.calls == 1
    assert result.retrieval_mode == "vector_only"
    assert result.degraded_reason == "empty"
    # Vector order, never the partial rerank order (which preferred chunk 5).
    assert result.parent_ids == [100, 101, 102, 103, 104]
    assert _degraded_counts(metrics)["reason=empty"] == 1


@pytest.mark.anyio
async def test_degraded_citations_only_use_recalled_chunks(monkeypatch):
    result, chunks = await _run(monkeypatch, _ExplodingReranker())

    recalled_ids = {chunk.id for chunk in chunks}
    assert result.sources
    assert {citation.chunk_id for citation in result.sources} <= recalled_ids


@pytest.mark.anyio
async def test_normal_rerank_keeps_mode_and_order(monkeypatch):
    metrics = MetricsRegistry()
    result, _ = await _run(
        monkeypatch, _OrderedReranker([4, 3, 2, 1, 0]), metrics=metrics
    )

    assert result.retrieval_mode == "hybrid"
    assert result.degraded_reason == ""
    assert result.parent_ids == [104, 103, 102, 101, 100]
    assert _degraded_counts(metrics) == {}


@pytest.mark.anyio
async def test_vector_recall_failure_degrades_to_keyword_only(monkeypatch):
    chunks, parents, sources, recalled = _world()

    async def broken_recall(session, vector, kb_type, k):
        raise RuntimeError("vector recall down")

    _install_repos(monkeypatch, recalled, parents, sources)
    monkeypatch.setattr(retriever.rag_repo, "vector_recall", broken_recall)
    reranker = _ExplodingReranker()

    result = await retrieve_parent_context(
        None, "查询", "policy", _providers(reranker)
    )

    assert result.retrieval_mode == "keyword_only"
    assert result.degraded_reason == "vector_failed"
    assert result.parent_ids == [100, 101, 102]


@pytest.mark.anyio
async def test_embedding_failure_degrades_to_keyword_only(monkeypatch):
    chunks, parents, sources, recalled = _world()
    _install_repos(monkeypatch, recalled, parents, sources)

    result = await retrieve_parent_context(
        None,
        "查询",
        "policy",
        Providers(
            embeddings=_ExplodingEmbeddings(), rerank=_ExplodingReranker()
        ),
    )

    assert result.retrieval_mode == "keyword_only"
    assert result.degraded_reason == "embedding_failed"
    assert result.parent_ids == [100, 101, 102]
