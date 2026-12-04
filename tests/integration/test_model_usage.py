"""Model usage persistence, aggregation, and administrator API tests."""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text, update

from app.core import usage as usage_service
from app.core.config import get_settings
from app.db.models import AgentRun, Conversation, ModelUsageRecord
from app.db.repositories import usage as usage_repo
from app.graph.builder import Container
from app.rag.retriever import Providers
from app.services import chat as chat_service
from app.services.chat import run_chat
from tests.fakes import FakeEmbeddings, FakeReranker
from tests.helpers import create_user


class _UsageChat:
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


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _login(client, username: str, password: str = "password123") -> str:
    response = await client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    return response.json()["token"]


async def _new_conversation(db_session, username: str):
    user = await create_user(db_session, username)
    conversation = Conversation(user_id=user.id, title="usage-record-test")
    db_session.add(conversation)
    await db_session.commit()
    await db_session.refresh(conversation)
    return user, conversation


async def _new_run(db_session, conversation_id: int) -> AgentRun:
    run = AgentRun(conversation_id=conversation_id, intent="chit_chat", trace={})
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)
    return run


def _priced_settings(price_version: str = "test-v1"):
    return get_settings().model_copy(
        update={
            "usage_model_prices": {"fake-usage-chat": (1000, 2000)},
            "usage_price_version": price_version,
        }
    )


async def _insert(
    db_session,
    *,
    conversation_id: int,
    agent_run_id: int,
    settings,
    records: list[dict],
) -> int:
    count = await usage_repo.insert_usage_records(
        db_session,
        conversation_id=conversation_id,
        agent_run_id=agent_run_id,
        records=records,
        settings=settings,
    )
    await db_session.commit()
    return count


@pytest.mark.anyio
async def test_agent_run_rows_match_trace_records(db_session):
    settings = get_settings().model_copy(
        update={
            "usage_tracking_enabled": True,
            "sentinel_enabled": False,
            "usage_model_prices": {"fake-usage-chat": (1000, 2000)},
            "usage_price_version": "test-v1",
        }
    )
    user, conversation = await _new_conversation(db_session, "usage-rows")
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
    trace_records = run.trace["usage"]["records"]
    rows = (
        await db_session.execute(
            select(ModelUsageRecord)
            .where(ModelUsageRecord.agent_run_id == run.id)
            .order_by(ModelUsageRecord.id)
        )
    ).scalars().all()

    assert len(rows) == len(trace_records) == 2
    for row, record in zip(rows, trace_records, strict=True):
        assert row.conversation_id == conversation.id
        assert row.agent_run_id == run.id
        assert row.provider == record["provider"]
        assert row.model == record["model"]
        assert row.purpose == record["purpose"]
        assert row.input_tokens == record["input_tokens"]
        assert row.output_tokens == record["output_tokens"]
        assert row.latency_ms == record["latency_ms"]
        assert row.status == record["status"]
        assert row.usage_missing is record["usage_missing"]
        assert row.unit_input_micros_per_1k == 1000
        assert row.unit_output_micros_per_1k == 2000
        assert row.price_version == "test-v1"
    assert [row.cost_micros for row in rows] == [14, 28]


@pytest.mark.anyio
async def test_price_snapshot_survives_configuration_change(db_session):
    settings_a = _priced_settings("price-a")
    user, conversation = await _new_conversation(db_session, "usage-snapshot")
    run = await _new_run(db_session, conversation.id)
    await _insert(
        db_session,
        conversation_id=conversation.id,
        agent_run_id=run.id,
        settings=settings_a,
        records=[
            {
                "provider": "chat",
                "model": "fake-usage-chat",
                "purpose": "answer",
                "input_tokens": 100,
                "output_tokens": 10,
                "status": "success",
                "usage_missing": False,
            }
        ],
    )
    first = (
        await db_session.execute(
            select(ModelUsageRecord).where(
                ModelUsageRecord.agent_run_id == run.id
            )
        )
    ).scalar_one()
    original_cost = first.cost_micros
    original_units = (
        first.unit_input_micros_per_1k,
        first.unit_output_micros_per_1k,
    )

    # Change the active price and write another row; the historical row must not
    # be recomputed from the new configuration.
    settings_b = _priced_settings("price-b")
    settings_b.usage_model_prices = {"fake-usage-chat": (9000, 8000)}
    await _insert(
        db_session,
        conversation_id=conversation.id,
        agent_run_id=run.id,
        settings=settings_b,
        records=[
            {
                "provider": "chat",
                "model": "fake-usage-chat",
                "purpose": "answer",
                "input_tokens": 100,
                "output_tokens": 10,
                "status": "success",
                "usage_missing": False,
            }
        ],
    )
    rows = (
        await db_session.execute(
            select(ModelUsageRecord)
            .where(ModelUsageRecord.agent_run_id == run.id)
            .order_by(ModelUsageRecord.id)
        )
    ).scalars().all()
    assert rows[0].cost_micros == original_cost == 120
    assert (
        rows[0].unit_input_micros_per_1k,
        rows[0].unit_output_micros_per_1k,
    ) == original_units == (1000, 2000)
    assert rows[0].price_version == "price-a"
    assert rows[1].cost_micros == 900 + 80
    assert rows[1].price_version == "price-b"


@pytest.mark.anyio
async def test_aggregates_match_manual_sums_and_admin_api(db_session, client):
    admin = await create_user(db_session, "usage-admin", role="admin")
    user, conversation_one = await _new_conversation(db_session, "usage-agg-1")
    _, conversation_two = await _new_conversation(db_session, "usage-agg-2")
    run_one = await _new_run(db_session, conversation_one.id)
    run_two = await _new_run(db_session, conversation_two.id)
    settings = _priced_settings()

    await _insert(
        db_session,
        conversation_id=conversation_one.id,
        agent_run_id=run_one.id,
        settings=settings,
        records=[
            {
                "provider": "chat",
                "model": "fake-usage-chat",
                "purpose": "answer",
                "input_tokens": 100,
                "output_tokens": 50,
                "status": "success",
                "usage_missing": False,
            },
            {
                "provider": "chat",
                "model": "unknown-model",
                "purpose": "router",
                "input_tokens": 10,
                "output_tokens": 5,
                "status": "success",
                "usage_missing": False,
            },
            {
                "provider": "chat",
                "model": "fake-usage-chat",
                "purpose": "answer",
                "input_tokens": None,
                "output_tokens": None,
                "status": "error",
                "usage_missing": True,
            },
        ],
    )
    await _insert(
        db_session,
        conversation_id=conversation_two.id,
        agent_run_id=run_two.id,
        settings=settings,
        records=[
            {
                "provider": "chat",
                "model": "fake-usage-chat",
                "purpose": "answer",
                "input_tokens": 200,
                "output_tokens": 25,
                "status": "success",
                "usage_missing": False,
            }
        ],
    )

    # Spread the rows across two UTC dates so the daily endpoint has real groups.
    rows = (
        await db_session.execute(select(ModelUsageRecord).order_by(ModelUsageRecord.id))
    ).scalars().all()
    timestamps = [
        datetime(2026, 12, 1, 23, 30, tzinfo=timezone.utc),
        datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 2, 0, 30, tzinfo=timezone.utc),
        datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc),
    ]
    for row, created_at in zip(rows, timestamps, strict=True):
        await db_session.execute(
            update(ModelUsageRecord)
            .where(ModelUsageRecord.id == row.id)
            .values(created_at=created_at)
        )
    await db_session.commit()

    by_conversation = await usage_repo.aggregate_by_conversation(db_session)
    assert by_conversation == [
        {
            "conversation_id": conversation_one.id,
            "calls": 3,
            "input_tokens": 110,
            "output_tokens": 55,
            "cost_micros": 200,
            "missing_calls": 1,
            "unpriced_calls": 1,
        },
        {
            "conversation_id": conversation_two.id,
            "calls": 1,
            "input_tokens": 200,
            "output_tokens": 25,
            "cost_micros": 250,
            "missing_calls": 0,
            "unpriced_calls": 0,
        },
    ]

    token = await _login(client, "usage-admin")
    response = await client.get(
        "/api/admin/usage/conversations", headers=_auth(token)
    )
    assert response.status_code == 200
    assert response.json() == by_conversation

    daily = await usage_repo.aggregate_by_day(db_session)
    assert daily == [
        {
            "date": date(2026, 12, 1),
            "calls": 2,
            "input_tokens": 110,
            "output_tokens": 55,
            "cost_micros": 200,
            "missing_calls": 0,
            "unpriced_calls": 1,
        },
        {
            "date": date(2026, 12, 2),
            "calls": 2,
            "input_tokens": 200,
            "output_tokens": 25,
            "cost_micros": 250,
            "missing_calls": 1,
            "unpriced_calls": 0,
        },
    ]
    daily_response = await client.get(
        "/api/admin/usage/daily", headers=_auth(token)
    )
    assert daily_response.status_code == 200
    assert daily_response.json() == [
        {**item, "date": item["date"].isoformat()} for item in daily
    ]

    # The API totals must equal a manual SQL SUM, not a recomputation.
    manual = (
        await db_session.execute(
            select(
                func.count(ModelUsageRecord.id),
                func.sum(ModelUsageRecord.input_tokens),
                func.sum(ModelUsageRecord.output_tokens),
                func.sum(ModelUsageRecord.cost_micros),
                func.count()
                .filter(ModelUsageRecord.usage_missing.is_(True)),
                func.count()
                .filter(ModelUsageRecord.unit_input_micros_per_1k.is_(None)),
            ).where(
                ModelUsageRecord.conversation_id == conversation_one.id
            )
        )
    ).one()
    assert tuple(manual) == (3, 110, 55, 200, 1, 1)
    assert by_conversation[0] == {
        "conversation_id": conversation_one.id,
        "calls": manual[0],
        "input_tokens": manual[1],
        "output_tokens": manual[2],
        "cost_micros": manual[3],
        "missing_calls": manual[4],
        "unpriced_calls": manual[5],
    }


@pytest.mark.anyio
async def test_unpriced_model_stays_null_and_is_counted(db_session):
    user, conversation = await _new_conversation(db_session, "usage-unpriced")
    run = await _new_run(db_session, conversation.id)
    settings = _priced_settings()
    await _insert(
        db_session,
        conversation_id=conversation.id,
        agent_run_id=run.id,
        settings=settings,
        records=[
            {
                "provider": "chat",
                "model": "not-configured",
                "purpose": "answer",
                "input_tokens": 100,
                "output_tokens": 50,
                "status": "success",
                "usage_missing": False,
            }
        ],
    )
    row = (
        await db_session.execute(
            select(ModelUsageRecord).where(
                ModelUsageRecord.agent_run_id == run.id
            )
        )
    ).scalar_one()
    assert row.unit_input_micros_per_1k is None
    assert row.unit_output_micros_per_1k is None
    assert row.price_version == "test-v1"
    assert row.cost_micros is None

    aggregate = (
        await usage_repo.aggregate_by_conversation(
            db_session, conversation_id=conversation.id
        )
    )[0]
    assert aggregate["unpriced_calls"] == 1
    assert aggregate["cost_micros"] is None
    assert aggregate["cost_micros"] != 0


@pytest.mark.anyio
async def test_missing_usage_is_counted_separately_from_unpriced(db_session):
    user, conversation = await _new_conversation(db_session, "usage-missing")
    run = await _new_run(db_session, conversation.id)
    settings = _priced_settings()
    await _insert(
        db_session,
        conversation_id=conversation.id,
        agent_run_id=run.id,
        settings=settings,
        records=[
            {
                "provider": "chat",
                "model": "fake-usage-chat",
                "purpose": "answer",
                "input_tokens": None,
                "output_tokens": None,
                "status": "error",
                "usage_missing": True,
            }
        ],
    )
    row = (
        await db_session.execute(
            select(ModelUsageRecord).where(
                ModelUsageRecord.agent_run_id == run.id
            )
        )
    ).scalar_one()
    assert row.cost_micros is None
    assert row.price_version == "test-v1"
    aggregate = (
        await usage_repo.aggregate_by_conversation(
            db_session, conversation_id=conversation.id
        )
    )[0]
    assert aggregate["missing_calls"] == 1
    assert aggregate["unpriced_calls"] == 0
    assert aggregate["cost_micros"] is None


@pytest.mark.anyio
async def test_usage_aggregate_requires_admin(db_session, client):
    customer = await create_user(db_session, "usage-customer", role="customer")
    await create_user(db_session, "usage-admin-auth", role="admin")

    unauthenticated = await client.get("/api/admin/usage/conversations")
    assert unauthenticated.status_code == 401
    unauthenticated_daily = await client.get("/api/admin/usage/daily")
    assert unauthenticated_daily.status_code == 401

    customer_token = await _login(client, customer.username)
    forbidden = await client.get(
        "/api/admin/usage/conversations", headers=_auth(customer_token)
    )
    assert forbidden.status_code == 403
    forbidden_daily = await client.get(
        "/api/admin/usage/daily", headers=_auth(customer_token)
    )
    assert forbidden_daily.status_code == 403

    admin_token = await _login(client, "usage-admin-auth")
    allowed = await client.get(
        "/api/admin/usage/conversations", headers=_auth(admin_token)
    )
    assert allowed.status_code == 200
    assert allowed.json() == []
    allowed_daily = await client.get(
        "/api/admin/usage/daily", headers=_auth(admin_token)
    )
    assert allowed_daily.status_code == 200
    assert allowed_daily.json() == []


@pytest.mark.anyio
async def test_usage_insert_failure_does_not_break_the_answer(
    db_session, monkeypatch
):
    settings = get_settings().model_copy(
        update={
            "usage_tracking_enabled": True,
            "sentinel_enabled": False,
            "usage_model_prices": {"fake-usage-chat": (1000, 2000)},
            "usage_price_version": "test-v1",
        }
    )
    user, conversation = await _new_conversation(db_session, "usage-failure")
    warnings: list[str] = []

    async def _boom(*args, **kwargs):
        raise RuntimeError("injected usage insert failure")

    monkeypatch.setattr(usage_repo, "insert_usage_records", _boom)
    monkeypatch.setattr(
        chat_service._LOGGER,
        "warning",
        lambda message, *args, **kwargs: warnings.append(message % args),
    )

    response = await run_chat(
        db_session,
        user,
        _container(settings, _UsageChat()),
        conversation.id,
        "讲个笑话",
    )

    assert response is not None
    assert response.answer
    run = (
        await db_session.execute(
            select(AgentRun)
            .where(AgentRun.conversation_id == conversation.id)
            .order_by(AgentRun.id.desc())
        )
    ).scalars().first()
    assert run is not None
    assert run.trace["usage"]["records"]
    assert warnings and "model usage persistence failed" in warnings[0]
    count = (
        await db_session.execute(
            select(func.count()).select_from(ModelUsageRecord)
        )
    ).scalar_one()
    assert count == 0


@pytest.mark.anyio
async def test_usage_table_has_no_sensitive_columns(db_session):
    rows = await db_session.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'model_usage_records'"
        )
    )
    columns = {row[0] for row in rows.fetchall()}
    assert {
        "id",
        "conversation_id",
        "agent_run_id",
        "provider",
        "model",
        "purpose",
        "input_tokens",
        "output_tokens",
        "latency_ms",
        "status",
        "usage_missing",
        "unit_input_micros_per_1k",
        "unit_output_micros_per_1k",
        "cost_micros",
        "price_version",
        "created_at",
    } <= columns
    assert not {
        "message",
        "content",
        "phone",
        "order_no",
        "prompt",
        "answer",
    } & columns
