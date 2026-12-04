"""Database connection failures surface as unavailable, never as a gap."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError

from app.core.states import KNOWLEDGE_RETRIEVAL_UNAVAILABLE_REASON
from app.graph import nodes
from app.graph.state import AgentState
from app.rag import retriever
from app.rag.rerank import RerankHit
from app.rag.retriever import Providers, RetrievalOutcome, retrieve_parent_context
from tests.fakes import FakeChat

RERANK_K = 5


def _db_error() -> OperationalError:
    return OperationalError(
        "SELECT 1", {}, Exception("server closed the connection unexpectedly")
    )


class _Embeddings:
    async def embed_query(self, text: str) -> list[float]:
        return [0.0, 0.0, 0.0]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 0.0, 0.0] for _ in texts]


class _Reranker:
    async def rerank(self, query, documents, top_n):
        return [
            RerankHit(index=index, score=1.0, document=documents[index])
            for index in range(min(top_n, len(documents)))
        ]


def _world():
    chunks = [
        SimpleNamespace(id=i + 1, parent_id=100 + i, content=f"子块{i + 1}")
        for i in range(3)
    ]
    parents = {
        100 + i: SimpleNamespace(
            id=100 + i,
            source_id=10 + i,
            content=f"父块{i + 1}",
            document_version_id=None,
            page_start=1,
            page_end=1,
            section_path="章节",
        )
        for i in range(3)
    }
    sources = {
        10 + i: SimpleNamespace(
            id=10 + i, name=f"资料{i + 1}", source_uri=f"p/{i + 1}.md", kb_type="policy"
        )
        for i in range(3)
    }
    recalled = [(chunk, 0.9 - i * 0.01) for i, chunk in enumerate(chunks)]
    return parents, sources, recalled


def _install(monkeypatch, *, vector=None, keyword=None, parents_error=None):
    parents, sources, recalled = _world()
    keyword_calls: list[str] = []

    async def vector_recall(session, vector_value, kb_type, k):
        if vector is None:
            return recalled[:k]
        return await vector(session, vector_value, kb_type, k)

    async def keyword_recall(session, query, kb_type, k):
        keyword_calls.append(query)
        if keyword is not None:
            return await keyword(session, query, kb_type, k)
        return recalled[:k]

    async def get_parents_by_ids(session, ids):
        if parents_error is not None:
            raise parents_error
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
    return keyword_calls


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
        "chat": FakeChat(""),
        "session": None,
        "providers": None,
    }
    base.update(overrides)
    return base


def test_only_connection_layer_errors_are_recognized():
    assert retriever.rag_repo.is_db_connection_error(_db_error()) is True
    assert retriever.rag_repo.is_db_connection_error(InterfaceError("x", {}, Exception())) is True

    class OperationalError(Exception):  # psycopg-style name, not SQLAlchemy
        pass

    assert retriever.rag_repo.is_db_connection_error(OperationalError("down")) is True
    assert retriever.rag_repo.is_db_connection_error(ValueError("bad sql")) is False
    assert (
        retriever.rag_repo.is_db_connection_error(
            IntegrityError("INSERT", {}, Exception("duplicate key"))
        )
        is False
    )


@pytest.mark.anyio
async def test_db_unavailable_returns_empty_sources_and_handoff(monkeypatch):
    async def broken_vector(session, vector, kb_type, k):
        raise _db_error()

    keyword_calls = _install(monkeypatch, vector=broken_vector)
    result = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        Providers(embeddings=_Embeddings(), rerank=_Reranker()),
        recall_k=12,
        rerank_k=RERANK_K,
    )

    assert result.retrieval_mode == "unavailable"
    assert result.degraded_reason == "db_unavailable"
    assert result.parent_ids == []
    assert result.sources == []
    assert result.context == ""
    assert result.is_empty is True
    assert keyword_calls == []

    async def return_unavailable(*args, **kwargs):
        return result

    monkeypatch.setattr(nodes, "retrieve_knowledge", return_unavailable)
    answer = await nodes.knowledge_node(_state(intent="policy_knowledge"))

    assert answer["intent"] == "handoff"
    assert answer["sources"] == []
    assert "知识检索服务暂时不可用" in answer["answer"]
    assert "已为您转人工处理" in answer["answer"]
    assert "未找到" not in answer["answer"]
    assert "订单不存在" not in answer["answer"]
    knowledge = answer["tool_evidence"]["knowledge"]
    assert knowledge["status"] == "retrieval_unavailable"
    assert knowledge["retrieval"] == {
        "mode": "unavailable",
        "reason": "db_unavailable",
        "empty": True,
    }
    assert answer["handoff"]["reason"] == KNOWLEDGE_RETRIEVAL_UNAVAILABLE_REASON


@pytest.mark.anyio
async def test_db_unavailable_differs_from_degraded_and_pure_gap(monkeypatch):
    def return_outcome(outcome):
        async def _inner(*args, **kwargs):
            return outcome

        return _inner

    unavailable = RetrievalOutcome(
        retrieval_mode="unavailable", degraded_reason="db_unavailable"
    )
    degraded = RetrievalOutcome(
        retrieval_mode="keyword_only", degraded_reason="embedding_failed"
    )
    pure_gap = RetrievalOutcome(
        retrieval_mode="hybrid", degraded_reason="no_result"
    )

    results = []
    for outcome in (unavailable, degraded, pure_gap):
        monkeypatch.setattr(nodes, "retrieve_knowledge", return_outcome(outcome))
        results.append(await nodes.knowledge_node(_state(intent="policy_knowledge")))

    outage, degraded_result, gap_result = results
    audits = [r["tool_evidence"]["knowledge"]["retrieval"] for r in results]
    reasons = [r["handoff"]["reason"] for r in results]

    assert outage["intent"] == "handoff"
    assert degraded_result["intent"] == "knowledge_gap"
    assert gap_result["intent"] == "knowledge_gap"
    assert len({a["mode"] for a in audits}) == 3
    assert len({a["reason"] for a in audits}) == 3
    assert len(set(reasons)) == 3
    assert outage["answer"] != degraded_result["answer"]
    assert outage["answer"] != gap_result["answer"]
    assert "检索服务降级" not in reasons[0]
    assert reasons[1] != "knowledge_unavailable"


@pytest.mark.anyio
async def test_db_error_in_keyword_recall_is_not_reported_as_vector_failed(monkeypatch):
    async def broken_vector(session, vector, kb_type, k):
        raise RuntimeError("vector recall down")

    async def broken_keyword(session, query, kb_type, k):
        raise _db_error()

    _install(monkeypatch, vector=broken_vector, keyword=broken_keyword)
    result = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        Providers(embeddings=_Embeddings(), rerank=_Reranker()),
        recall_k=12,
        rerank_k=RERANK_K,
    )

    assert result.retrieval_mode == "unavailable"
    assert result.degraded_reason == "db_unavailable"


@pytest.mark.anyio
async def test_db_error_during_parent_expansion_is_unavailable(monkeypatch):
    _install(monkeypatch, parents_error=_db_error())
    result = await retrieve_parent_context(
        None,
        "退货规则是什么",
        "policy",
        Providers(embeddings=_Embeddings(), rerank=_Reranker()),
        recall_k=12,
        rerank_k=RERANK_K,
    )

    assert result.retrieval_mode == "unavailable"
    assert result.degraded_reason == "db_unavailable"
    assert result.sources == []
    assert result.context == ""


@pytest.mark.anyio
async def test_non_connection_keyword_error_still_propagates(monkeypatch):
    async def broken_vector(session, vector, kb_type, k):
        raise RuntimeError("vector recall down")

    async def broken_keyword(session, query, kb_type, k):
        raise ValueError("bad query")

    _install(monkeypatch, vector=broken_vector, keyword=broken_keyword)
    with pytest.raises(ValueError, match="bad query"):
        await retrieve_parent_context(
            None,
            "退货规则是什么",
            "policy",
            Providers(embeddings=_Embeddings(), rerank=_Reranker()),
            recall_k=12,
            rerank_k=RERANK_K,
        )
