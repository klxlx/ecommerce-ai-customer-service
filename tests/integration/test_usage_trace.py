"""AgentRun trace integration for per-turn usage collection."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core import usage as usage_service
from app.core.config import get_settings
from app.db.models import AgentRun, Conversation
from app.graph.builder import Container
from app.rag.retriever import Providers
from app.services.chat import run_chat
from tests.fakes import FakeEmbeddings, FakeReranker
from tests.helpers import create_user


class _UsageChat:
    """Routes once, then answers, recording usage at each provider call."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, messages, model=None):
        self.calls += 1
        usage_service.record(
            provider="chat",
            model=model or "fake-usage-chat",
            input_tokens=10 if self.calls == 1 else 20,
            output_tokens=2 if self.calls == 1 else 4,
            latency_ms=1.0,
            status="success",
        )
        if self.calls == 1:
            return '{"intent": "chit_chat", "slots": {}}'
        return "好呀，我给你讲个轻松的小笑话。"


def _container(settings, chat) -> Container:
    return Container(
        chat=chat,
        providers=Providers(
            embeddings=FakeEmbeddings(), rerank=FakeReranker()
        ),
        settings=settings,
        agents=SimpleNamespace(
            router=None,
            knowledge=None,
            chitchat=SimpleNamespace(model=None),
        ),
        cache_embeddings=FakeEmbeddings(),
    )


async def _new_conversation(db_session, username: str):
    user = await create_user(db_session, username)
    conversation = Conversation(user_id=user.id, title="usage-test")
    db_session.add(conversation)
    await db_session.commit()
    await db_session.refresh(conversation)
    return user, conversation


@pytest.mark.anyio
async def test_usage_is_persisted_on_agent_run_trace(db_session):
    settings = get_settings().model_copy(
        update={"usage_tracking_enabled": True, "sentinel_enabled": False}
    )
    user, conversation = await _new_conversation(
        db_session, "usage-trace-on"
    )
    chat = _UsageChat()

    response = await run_chat(
        db_session,
        user,
        _container(settings, chat),
        conversation.id,
        "讲个笑话",
    )

    assert response is not None
    run = (
        await db_session.execute(
            select(AgentRun)
            .where(AgentRun.conversation_id == conversation.id)
            .order_by(AgentRun.id.desc())
        )
    ).scalars().first()
    assert run is not None
    usage_trace = run.trace["usage"]
    assert [record["purpose"] for record in usage_trace["records"]] == [
        "router",
        "answer",
    ]
    assert usage_trace["totals"] == {"input": 30, "output": 6, "calls": 2}


@pytest.mark.anyio
async def test_usage_key_is_absent_when_switch_is_off(db_session):
    settings = get_settings().model_copy(
        update={"usage_tracking_enabled": False, "sentinel_enabled": False}
    )
    user, conversation = await _new_conversation(
        db_session, "usage-trace-off"
    )
    chat = _UsageChat()

    response = await run_chat(
        db_session,
        user,
        _container(settings, chat),
        conversation.id,
        "讲个笑话",
    )

    assert response is not None
    run = (
        await db_session.execute(
            select(AgentRun)
            .where(AgentRun.conversation_id == conversation.id)
            .order_by(AgentRun.id.desc())
        )
    ).scalars().first()
    assert run is not None
    assert "usage" not in run.trace
    assert chat.calls == 2
