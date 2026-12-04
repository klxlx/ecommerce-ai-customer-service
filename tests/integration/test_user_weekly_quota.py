"""Integration tests for the per-user weekly priced-cost quota gate."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.api.deps import get_container
from app.core.config import get_settings
from app.core.metrics import MetricsRegistry
from app.db.models import AgentRun, ChatMessage, Conversation, ModelUsageRecord
from app.db.session import create_session_factory
from app.graph.builder import Container
from app.main import create_app
from app.rag.retriever import Providers
from app.services import quota
from app.services.chat import run_chat
from tests.fakes import FakeChat, FakeEmbeddings, FakeReranker
from tests.helpers import create_user


class CountingChat:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, messages, model=None):
        self.calls += 1
        if self.calls == 1:
            return '{"intent": "chit_chat", "slots": {}}'
        return "你好呀，很高兴见到你。"


def _settings(limit_micros: int):
    return get_settings().model_copy(
        update={
            "user_weekly_cost_limit_micros": limit_micros,
            "usage_tracking_enabled": False,
            "sentinel_enabled": False,
        }
    )


def _container(settings, chat) -> Container:
    return Container(
        chat=chat,
        providers=Providers(
            embeddings=FakeEmbeddings(), rerank=FakeReranker()
        ),
        settings=settings,
        metrics=MetricsRegistry(),
        agents=SimpleNamespace(
            router=None,
            knowledge=None,
            chitchat=SimpleNamespace(model=None),
        ),
        cache_embeddings=FakeEmbeddings(),
    )


async def _conversation(db_session, username: str):
    user = await create_user(db_session, username)
    conversation = Conversation(user_id=user.id, title="quota-test")
    db_session.add(conversation)
    await db_session.commit()
    await db_session.refresh(conversation)
    return user, conversation


async def _seed_usage(
    db_session,
    *,
    user_id: int,
    cost_micros: int | None,
    created_at: datetime,
) -> AgentRun:
    conversation = Conversation(user_id=user_id, title="quota-seed")
    db_session.add(conversation)
    await db_session.flush()
    run = AgentRun(conversation_id=conversation.id, intent="seed", trace={})
    db_session.add(run)
    await db_session.flush()
    db_session.add(
        ModelUsageRecord(
            conversation_id=conversation.id,
            agent_run_id=run.id,
            provider="chat",
            model="qwen-flash",
            purpose="answer",
            input_tokens=10,
            output_tokens=2,
            latency_ms=1.0,
            status="success",
            usage_missing=False,
            unit_input_micros_per_1k=150 if cost_micros is not None else None,
            unit_output_micros_per_1k=1500 if cost_micros is not None else None,
            cost_micros=cost_micros,
            price_version="2026-12",
            created_at=created_at,
        )
    )
    await db_session.commit()
    await db_session.refresh(run)
    return run


def _current_week_time() -> datetime:
    return quota.week_start(datetime.now(timezone.utc)) + timedelta(minutes=1)


@pytest.mark.anyio
async def test_user_over_weekly_limit_is_blocked_before_any_model_call(
    db_session,
):
    user, conversation = await _conversation(db_session, "quota-blocked")
    await _seed_usage(
        db_session,
        user_id=user.id,
        cost_micros=1000,
        created_at=_current_week_time(),
    )
    settings = _settings(1000)
    chat = CountingChat()
    container = _container(settings, chat)
    metrics = container.metrics

    response = await run_chat(
        db_session,
        user,
        container,
        conversation.id,
        "你好",
    )

    assert response is not None
    assert response.answer == quota.QUOTA_EXCEEDED_REPLY
    assert "下周一会恢复" in response.answer
    assert response.intent == "quota_blocked"
    assert response.conversation_id == conversation.id
    assert chat.calls == 0
    assert metrics.snapshot()["counters"]["chat.quota.blocked.total"]["value"] == 1

    blocked_run = (
        await db_session.execute(
            select(AgentRun).where(
                AgentRun.conversation_id == conversation.id,
                AgentRun.intent == "quota_blocked",
            )
        )
    ).scalar_one()
    assert response.trace_id == blocked_run.id
    assert set(blocked_run.trace) == {"quota"}
    trace_quota = blocked_run.trace["quota"]
    assert trace_quota["blocked"] is True
    assert trace_quota["used_micros"] == 1000
    assert trace_quota["limit_micros"] == 1000
    assert trace_quota["window_start"].endswith("+08:00")
    assert "usage" not in blocked_run.trace

    messages = (
        await db_session.execute(
            select(ChatMessage)
            .where(ChatMessage.conversation_id == conversation.id)
            .order_by(ChatMessage.id)
        )
    ).scalars().all()
    user_messages = [item for item in messages if item.role == "user"]
    assert len(user_messages) == 1
    assert user_messages[0].content == "你好"
    assistant = [item for item in messages if item.role == "assistant"][-1]
    assert assistant.content == quota.QUOTA_EXCEEDED_REPLY
    assert assistant.intent == "quota_blocked"
    assert assistant.trace_id == blocked_run.id
    assert response.message_id == assistant.id

    usage_count = (
        await db_session.execute(
            select(func.count())
            .select_from(ModelUsageRecord)
            .where(ModelUsageRecord.agent_run_id == blocked_run.id)
        )
    ).scalar_one()
    assert usage_count == 0


@pytest.mark.anyio
async def test_previous_week_spend_does_not_block_the_current_week(db_session):
    user, conversation = await _conversation(db_session, "quota-old-week")
    previous_week = quota.week_start(datetime.now(timezone.utc)) - timedelta(
        seconds=1
    )
    await _seed_usage(
        db_session,
        user_id=user.id,
        cost_micros=50_000,
        created_at=previous_week,
    )
    chat = CountingChat()

    response = await run_chat(
        db_session,
        user,
        _container(_settings(1000), chat),
        conversation.id,
        "讲个笑话",
    )

    assert response is not None
    assert response.intent != "quota_blocked"
    assert chat.calls > 0


@pytest.mark.anyio
async def test_unpriced_spend_does_not_consume_the_quota(db_session):
    user, conversation = await _conversation(db_session, "quota-unpriced")
    await _seed_usage(
        db_session,
        user_id=user.id,
        cost_micros=None,
        created_at=_current_week_time(),
    )
    chat = CountingChat()

    response = await run_chat(
        db_session,
        user,
        _container(_settings(1), chat),
        conversation.id,
        "讲个笑话",
    )

    assert response is not None
    assert response.intent != "quota_blocked"
    assert chat.calls > 0


@pytest.mark.anyio
async def test_zero_limit_leaves_the_existing_path_unchanged(db_session):
    user, conversation = await _conversation(db_session, "quota-disabled")
    await _seed_usage(
        db_session,
        user_id=user.id,
        cost_micros=999_999_999,
        created_at=_current_week_time(),
    )
    chat = CountingChat()

    response = await run_chat(
        db_session,
        user,
        _container(_settings(0), chat),
        conversation.id,
        "讲个笑话",
    )

    assert response is not None
    assert response.intent != "quota_blocked"
    assert chat.calls > 0


@pytest.mark.anyio
async def test_streaming_quota_block_returns_done_without_model_calls(db_session):
    user, conversation = await _conversation(db_session, "quota-stream-blocked")
    await _seed_usage(
        db_session,
        user_id=user.id,
        cost_micros=1000,
        created_at=_current_week_time(),
    )
    settings = _settings(1000)
    chat = FakeChat()
    app = create_app(
        settings=settings,
        session_factory=create_session_factory(settings.database_url),
    )
    app.dependency_overrides[get_container] = lambda: _container(settings, chat)
    transport = ASGITransport(app=app)

    async with AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": "quota-stream-blocked", "password": "password123"},
        )
        token = login.json()["token"]
        response = await client.post(
            f"/api/conversations/{conversation.id}/messages/stream",
            json={"content": "讲个笑话"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    assert "event: done" in response.text
    done_events = [
        json.loads(line.removeprefix("data:"))
        for line in response.text.splitlines()
        if line.startswith("data:") and '"message_id"' in line
    ]
    assert len(done_events) == 1
    done = done_events[0]
    assert done["intent"] == "quota_blocked"
    assert done["answer"] == quota.QUOTA_EXCEEDED_REPLY
    assert chat.calls == []
