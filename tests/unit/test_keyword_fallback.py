"""Embedding / vector failures fall back to literal keyword recall."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.config import get_settings
from app.core.errors import ProviderTimeoutError
from app.graph import nodes
from app.graph.state import AgentState
from app.rag import retriever
from app.rag.rerank import RerankHit
from app.rag.retriever import Providers, retrieve_parent_context
from app.services import semantic_cache
from tests.fakes import FakeChat

RERANK_K = 5


class _Embeddings:
    async def embed_query(self, text: str) -> list[float]:
        return [0.0, 0.0, 0.0]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 0.0, 0.0] for _ in texts]


class _ExplodingEmbeddings(_Embeddings):
    async def embed_query(self, text: str) -> list[float]:
        raise RuntimeError("embedding backend down")


class _TimeoutEmbeddings(_Embeddings):
    async def embed_query(self, text: str) -> list[float]:
        raise ProviderTimeoutError("embeddings", "attempt timed out")


class _CountingReranker:
    def __init__(self, order: list[int] | None = None) -> None:
        self.calls = 0
        self.order = order

    async def rerank(self, query, documents, top_n):
        self.calls += 1
        order = self.order or list(range(min(top_n, len(documents))))
        return [
            RerankHit(
                index=index,
                score=1.0 - rank / (len(order) + 1),
                document=documents[index],
            )
            for rank, index in enumerate(order[:top_n])
        ]


def _world():
    chunks = [
        SimpleNamespace(id=i + 1, parent_id=100 + i, content=f"子块{i + 1}")
        for i in range(6)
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
        for i in range(6)
    }
    sources = {
        10 + i: SimpleNamespace(
            id=10 + i,
            name=f"资料{i + 1}",
            source_uri=f"p/{i + 1}.md",
            kb_type="policy",
        )
        for i in range(6)
    }
    recalled = [(chunk, 0.90 - i * 0.01) for i, chunk in enumerate(chunks)]
    return chunks, parents, sources, recalled


def _install(monkeypatch, *, vector=None, keyword=None):
    chunks, parents, sources, recalled = _world()

    async def vector_recall(session, vector_value, kb_type, k):
        if vector is None:
            return recalled[:k]
        return await vector(session, vector_value, kb_type, k)

    keyword_calls: list[tuple[str, int]] = []
    hits = recalled[:3] if keyword is None else keyword

    async def keyword_recall(session, query, kb_type, k):
        keyword_calls.append((query, k))
        return hits[:k]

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
    return chunks, keyword_calls


def _providers(embeddings, rerank) -> Providers:
    return Providers(embeddings=embeddings, rerank=rerank)


def _state(**overrides) -> AgentState:
    base: AgentState = {
        "user_message": "退货规则是什么",
        "user_id": 1,
        "history": [],
        "slots": {},
        "sources": [],
        "tool_evidence": {},
        "chit_chat_streak": 0,
        "clarification_attempts": 0,
        "chat": FakeChat("签收后七天内可申请无理由退货，请保持商品完好。"),
        "session": None,
        "providers": None,
    }
    base.update(overrides)
    return base


@pytest.mark.anyio
async def test_embedding_exception_degrades_to_keyword_only(monkeypatch):
    _, keyword_calls = _install(monkeypatch)
    reranker = _CountingReranker()

    result = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        _providers(_ExplodingEmbeddings(), reranker),
        recall_k=12,
        rerank_k=RERANK_K,
    )

    assert result.retrieval_mode == "keyword_only"
    assert result.degraded_reason == "embedding_failed"
    assert result.parent_ids == [100, 101, 102]
    assert result.sources
    assert reranker.calls == 0
    assert len(keyword_calls) == 1


@pytest.mark.anyio
async def test_embedding_timeout_degrades_to_keyword_only(monkeypatch):
    _install(monkeypatch)
    reranker = _CountingReranker()

    result = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        _providers(_TimeoutEmbeddings(), reranker),
        recall_k=12,
        rerank_k=RERANK_K,
    )

    assert result.retrieval_mode == "keyword_only"
    assert result.degraded_reason == "embedding_failed"
    assert result.parent_ids == [100, 101, 102]
    assert reranker.calls == 0


@pytest.mark.anyio
async def test_vector_recall_exception_degrades_to_keyword_only(monkeypatch):
    async def broken_recall(session, vector, kb_type, k):
        raise RuntimeError("vector recall down")

    _install(monkeypatch, vector=broken_recall)
    reranker = _CountingReranker()

    result = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        _providers(_Embeddings(), reranker),
        recall_k=12,
        rerank_k=RERANK_K,
    )

    assert result.retrieval_mode == "keyword_only"
    assert result.degraded_reason == "vector_failed"
    assert result.parent_ids == [100, 101, 102]
    assert reranker.calls == 0


@pytest.mark.anyio
async def test_vector_failed_keyword_gap_keeps_vector_failed_reason(monkeypatch):
    async def broken_recall(session, vector, kb_type, k):
        raise RuntimeError("vector recall down")

    _install(monkeypatch, vector=broken_recall, keyword=[])
    result = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        _providers(_Embeddings(), _CountingReranker()),
        recall_k=12,
        rerank_k=RERANK_K,
    )

    assert result.is_empty is True
    assert result.retrieval_mode == "keyword_only"
    assert result.degraded_reason == "vector_failed"


@pytest.mark.anyio
async def test_degraded_keyword_gap_keeps_cause_and_empty_flag(monkeypatch):
    _, keyword_calls = _install(monkeypatch, keyword=[])

    gap = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        _providers(_ExplodingEmbeddings(), _CountingReranker()),
        recall_k=12,
        rerank_k=RERANK_K,
    )
    assert gap.is_empty is True
    assert gap.retrieval_mode == "keyword_only"
    assert gap.degraded_reason == "embedding_failed"

    async def return_gap(*args, **kwargs):
        return gap

    monkeypatch.setattr(nodes, "retrieve_knowledge", return_gap)
    gap_result = await nodes.knowledge_node(_state(intent="policy_knowledge"))

    assert gap_result["intent"] == "knowledge_gap"
    assert gap_result["handoff"]
    assert gap_result["tool_evidence"]["knowledge"]["status"] == "not_found"
    degraded_audit = gap_result["tool_evidence"]["knowledge"]["retrieval"]
    assert degraded_audit == {
        "mode": "keyword_only",
        "reason": "embedding_failed",
        "empty": True,
    }
    assert "检索服务降级，未能完成语义检索" in gap_result["handoff"]["reason"]
    assert "mode=keyword_only" in gap_result["handoff"]["reason"]
    assert "reason=embedding_failed" in gap_result["handoff"]["reason"]

    # Same failure, but keyword recall finds something: the customer gets an
    # answer and the audit records the service failure instead of a gap.
    _install(monkeypatch)
    answered = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        _providers(_ExplodingEmbeddings(), _CountingReranker()),
        recall_k=12,
        rerank_k=RERANK_K,
    )

    async def return_answered(*args, **kwargs):
        return answered

    monkeypatch.setattr(nodes, "retrieve_knowledge", return_answered)
    answered_result = await nodes.knowledge_node(_state(intent="policy_knowledge"))

    assert "handoff" not in answered_result
    assert answered_result["tool_evidence"]["retrieval"] == {
        "mode": "keyword_only",
        "reason": "embedding_failed",
        "empty": False,
    }
    assert degraded_audit["empty"] is True
    assert answered_result["tool_evidence"]["retrieval"]["empty"] is False
    assert keyword_calls


@pytest.mark.anyio
async def test_pure_knowledge_gap_is_no_result_and_keeps_original_handoff_reason(
    monkeypatch,
):
    async def empty_vector(session, vector, kb_type, k):
        return []

    _install(monkeypatch, vector=empty_vector)
    gap = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        _providers(_Embeddings(), _CountingReranker()),
        recall_k=12,
        rerank_k=RERANK_K,
    )

    assert gap.is_empty is True
    assert gap.retrieval_mode == "hybrid"
    assert gap.degraded_reason == "no_result"

    async def return_gap(*args, **kwargs):
        return gap

    monkeypatch.setattr(nodes, "retrieve_knowledge", return_gap)
    pure_result = await nodes.knowledge_node(_state(intent="policy_knowledge"))

    assert pure_result["intent"] == "knowledge_gap"
    assert pure_result["handoff"]
    pure_audit = pure_result["tool_evidence"]["knowledge"]["retrieval"]
    assert pure_audit == {
        "mode": "hybrid",
        "reason": "no_result",
        "empty": True,
    }
    assert pure_result["handoff"]["reason"] == "knowledge_unavailable"
    assert "检索服务降级" not in pure_result["handoff"]["reason"]

    # The degraded gap and the pure gap must be distinguishable on both axes.
    assert pure_audit != {
        "mode": "keyword_only",
        "reason": "embedding_failed",
        "empty": True,
    }
    assert pure_result["handoff"]["reason"] != (
        "检索服务降级，未能完成语义检索（mode=keyword_only, "
        "reason=embedding_failed）"
    )


@pytest.mark.anyio
async def test_normal_path_keeps_hybrid_order_and_skips_keyword(monkeypatch):
    _, keyword_calls = _install(monkeypatch)
    reranker = _CountingReranker(order=[4, 3, 2, 1, 0])

    result = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        _providers(_Embeddings(), reranker),
        recall_k=12,
        rerank_k=RERANK_K,
    )

    assert result.retrieval_mode == "hybrid"
    assert result.degraded_reason == ""
    assert len(result.parent_ids) == 5
    assert result.parent_ids == [104, 103, 102, 101, 100]
    assert keyword_calls == []


@pytest.mark.anyio
async def test_semantic_cache_skips_search_when_embedding_fails(monkeypatch):
    search_calls: list[object] = []

    async def spy_search(*args, **kwargs):
        search_calls.append(args)
        raise AssertionError("cache search must not run without embeddings")

    monkeypatch.setattr(semantic_cache.cache_repo, "search", spy_search)

    hit = await semantic_cache.lookup(
        None,
        "退货规则是什么",
        _ExplodingEmbeddings(),
        get_settings(),
    )

    assert hit is None
    assert search_calls == []
