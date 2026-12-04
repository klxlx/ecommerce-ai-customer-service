"""Integration tests for the administrator per-user usage endpoint."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.db.models import AgentRun, Conversation, ModelUsageRecord
from tests.helpers import create_user


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _login(client, username: str) -> str:
    response = await client.post(
        "/api/auth/login",
        json={"username": username, "password": "password123"},
    )
    assert response.status_code == 200
    return response.json()["token"]


async def _seed_usage(
    db_session,
    *,
    user_id: int,
    created_at: datetime,
    input_tokens: int,
    output_tokens: int,
    cost_micros: int | None,
) -> None:
    conversation = Conversation(user_id=user_id, title="usage-users-test")
    db_session.add(conversation)
    await db_session.flush()
    run = AgentRun(
        conversation_id=conversation.id,
        intent="chit_chat",
        trace={},
    )
    db_session.add(run)
    await db_session.flush()
    db_session.add(
        ModelUsageRecord(
            conversation_id=conversation.id,
            agent_run_id=run.id,
            provider="chat",
            model="qwen-flash" if cost_micros is not None else "unpriced-model",
            purpose="answer",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=2.0,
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


@pytest.mark.anyio
async def test_usage_users_requires_an_admin_token(db_session, client):
    customer = await create_user(db_session, "usage-users-customer")
    customer_token = await _login(client, customer.username)

    unauthenticated = await client.get("/api/admin/usage/users")
    forbidden = await client.get(
        "/api/admin/usage/users",
        headers=_auth(customer_token),
    )

    assert unauthenticated.status_code == 401
    assert forbidden.status_code == 403


@pytest.mark.anyio
async def test_usage_users_aggregates_and_orders_by_cost(db_session, client):
    await create_user(db_session, "usage-users-admin", role="admin")
    user_a = await create_user(db_session, "usage-users-a")
    user_b = await create_user(db_session, "usage-users-b")
    user_c = await create_user(db_session, "usage-users-c")
    base = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    await _seed_usage(
        db_session,
        user_id=user_a.id,
        created_at=base,
        input_tokens=40,
        output_tokens=4,
        cost_micros=500,
    )
    await _seed_usage(
        db_session,
        user_id=user_a.id,
        created_at=base - timedelta(days=10),
        input_tokens=999,
        output_tokens=99,
        cost_micros=99_999,
    )
    await _seed_usage(
        db_session,
        user_id=user_b.id,
        created_at=base + timedelta(minutes=1),
        input_tokens=100,
        output_tokens=10,
        cost_micros=2000,
    )
    await _seed_usage(
        db_session,
        user_id=user_c.id,
        created_at=base + timedelta(minutes=2),
        input_tokens=7,
        output_tokens=3,
        cost_micros=None,
    )

    token = await _login(client, "usage-users-admin")
    response = await client.get(
        "/api/admin/usage/users",
        params={
            "start_at": (base - timedelta(days=1)).isoformat(),
            "end_at": (base + timedelta(days=1)).isoformat(),
        },
        headers=_auth(token),
    )

    assert response.status_code == 200
    assert response.json() == [
        {
            "user_id": user_b.id,
            "username": "usage-users-b",
            "calls": 1,
            "input_tokens": 100,
            "output_tokens": 10,
            "cost_micros": 2000,
            "missing_calls": 0,
            "unpriced_calls": 0,
        },
        {
            "user_id": user_a.id,
            "username": "usage-users-a",
            "calls": 1,
            "input_tokens": 40,
            "output_tokens": 4,
            "cost_micros": 500,
            "missing_calls": 0,
            "unpriced_calls": 0,
        },
        {
            "user_id": user_c.id,
            "username": "usage-users-c",
            "calls": 1,
            "input_tokens": 7,
            "output_tokens": 3,
            "cost_micros": None,
            "missing_calls": 0,
            "unpriced_calls": 1,
        },
    ]


@pytest.mark.anyio
async def test_usage_users_returns_empty_list(db_session, client):
    await create_user(db_session, "usage-users-empty-admin", role="admin")
    token = await _login(client, "usage-users-empty-admin")

    response = await client.get(
        "/api/admin/usage/users",
        headers=_auth(token),
    )

    assert response.status_code == 200
    assert response.json() == []
