"""Knowledge node audit: retrieval mode survives into the trace payload."""

from __future__ import annotations

import pytest

from app.context.builder import attach_retrieval_audit
from app.graph import nodes
from app.graph.state import AgentState
from app.rag.retriever import RetrievalOutcome
from app.schemas.knowledge import SourceCitation
from tests.fakes import FakeChat

CITATION = SourceCitation(
    title="退货政策",
    source_uri="p/policy.md",
    kb_type="policy",
    parent_id=71,
    chunk_id=12,
    score=0.88,
    document_version_id=None,
    file_name="",
    checksum="",
    page_start=1,
    page_end=2,
    section_path="售后 > 退货",
)


def _state(**overrides) -> AgentState:
    base: AgentState = {
        "user_message": "七天无理由怎么退",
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


def _outcome(mode: str, reason: str) -> RetrievalOutcome:
    return RetrievalOutcome(
        sources=[CITATION],
        context="【退货政策】\n签收后七天内可申请无理由退货。",
        parent_ids=[71],
        retrieval_mode=mode,
        degraded_reason=reason,
    )


@pytest.mark.anyio
async def test_degraded_knowledge_answer_records_mode_without_handoff(monkeypatch):
    async def fake_retrieve(*args, **kwargs):
        return _outcome("vector_only", "timeout")

    monkeypatch.setattr(nodes, "retrieve_knowledge", fake_retrieve)

    result = await nodes.knowledge_node(_state(intent="policy_knowledge"))

    expected = {"mode": "vector_only", "reason": "timeout", "empty": False}
    assert result["tool_evidence"]["retrieval"] == expected
    assert result["context_manifest"]["retrieval"] == expected
    assert "handoff" not in result
    assert result["sources"][0]["chunk_id"] == CITATION.chunk_id
    assert result["grounding_context"].startswith("【退货政策】")


@pytest.mark.anyio
async def test_normal_knowledge_answer_records_hybrid(monkeypatch):
    async def fake_retrieve(*args, **kwargs):
        return _outcome("hybrid", "")

    monkeypatch.setattr(nodes, "retrieve_knowledge", fake_retrieve)

    result = await nodes.knowledge_node(_state(intent="product_knowledge"))

    assert result["tool_evidence"]["retrieval"] == {
        "mode": "hybrid",
        "reason": "",
        "empty": False,
    }
    assert result["context_manifest"]["retrieval"] == {
        "mode": "hybrid",
        "reason": "",
        "empty": False,
    }


def test_manifest_audit_keeps_existing_keys():
    manifest = {"purpose": "knowledge_answer", "total_chars": 120}

    enriched = attach_retrieval_audit(
        manifest, retrieval_mode="vector_only", degraded_reason="exception"
    )

    assert enriched["purpose"] == "knowledge_answer"
    assert enriched["total_chars"] == 120
    assert enriched["retrieval"] == {
        "mode": "vector_only",
        "reason": "exception",
        "empty": False,
    }
    assert "retrieval" not in manifest


def test_manifest_audit_works_without_context_engine():
    enriched = attach_retrieval_audit(
        None, retrieval_mode="vector_only", degraded_reason="empty"
    )

    assert enriched == {
        "retrieval": {
            "mode": "vector_only",
            "reason": "empty",
            "empty": False,
        }
    }
