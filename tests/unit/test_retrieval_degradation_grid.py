"""One assertion per degradation-matrix cell: mode, reason, ticket, wording."""

from __future__ import annotations

import pytest

from app.graph import nodes
from app.graph.state import AgentState
from app.rag.retriever import RetrievalOutcome
from tests.fakes import FakeChat

NORMAL_ANSWER = "正常回答：来源片段如下。"


def _state() -> AgentState:
    return {
        "user_message": "退货规则是什么",
        "user_id": 1,
        "history": [],
        "slots": {},
        "sources": [],
        "tool_evidence": {},
        "chit_chat_streak": 0,
        "clarification_attempts": 0,
        "chat": FakeChat(NORMAL_ANSWER),
        "session": None,
        "providers": None,
        "intent": "policy_knowledge",
    }


def _outcome(mode: str, reason: str, *, hit: bool) -> RetrievalOutcome:
    if hit:
        return RetrievalOutcome(
            retrieval_mode=mode,
            degraded_reason=reason,
            context="命中片段内容",
            parent_ids=[1],
        )
    return RetrievalOutcome(retrieval_mode=mode, degraded_reason=reason)


CASES = [
    ("hybrid", "", True),
    ("vector_only", "exception", True),
    ("vector_only", "timeout", True),
    ("vector_only", "empty", True),
    ("keyword_only", "embedding_failed", True),
    ("keyword_only", "vector_failed", True),
    ("hybrid", "no_result", False),
    ("keyword_only", "embedding_failed", False),
    ("keyword_only", "vector_failed", False),
    ("unavailable", "db_unavailable", False),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("mode", "reason", "hit"), CASES)
async def test_matrix_cell_mode_reason_ticket_and_wording(
    monkeypatch, mode, reason, hit
):
    async def return_outcome(*args, **kwargs):
        return _outcome(mode, reason, hit=hit)

    monkeypatch.setattr(nodes, "retrieve_knowledge", return_outcome)
    result = await nodes.knowledge_node(_state())

    if hit:
        assert "handoff" not in result
        assert result["tool_evidence"]["retrieval"] == {
            "mode": mode,
            "reason": reason,
            "empty": False,
        }
        assert result["answer"] == NORMAL_ANSWER
        return

    knowledge = result["tool_evidence"]["knowledge"]
    assert knowledge["retrieval"] == {
        "mode": mode,
        "reason": reason,
        "empty": True,
    }
    assert result["handoff"]
    if mode == "unavailable":
        assert result["intent"] == "handoff"
        assert "知识检索服务暂时不可用" in result["answer"]
        assert result["handoff"]["reason"] == "知识检索服务不可用，已转人工"
        return

    assert result["intent"] == "knowledge_gap"
    assert result["answer"].startswith("抱歉，我还暂时找不到")
    if mode == "hybrid" and reason == "no_result":
        assert result["handoff"]["reason"] == "knowledge_unavailable"
    else:
        assert "检索服务降级" in result["handoff"]["reason"]
        assert f"mode={mode}" in result["handoff"]["reason"]
        assert f"reason={reason}" in result["handoff"]["reason"]
