"""Administrator-only, read-only model usage aggregates."""

from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session, rate_limit_admin
from app.db.models import User
from app.db.repositories import usage as usage_repo

router = APIRouter()


class UsageAggregate(BaseModel):
    calls: int
    input_tokens: int
    output_tokens: int
    cost_micros: int | None
    missing_calls: int
    unpriced_calls: int


class ConversationUsage(UsageAggregate):
    conversation_id: int


class UserUsage(UsageAggregate):
    user_id: int
    username: str


class DailyUsage(UsageAggregate):
    date: date


@router.get(
    "/usage/conversations",
    response_model=list[ConversationUsage],
    summary="按会话聚合模型用量",
)
async def usage_by_conversation(
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
    conversation_id: int | None = Query(default=None, ge=1),
    _admin: User = Depends(rate_limit_admin),
    session: AsyncSession = Depends(get_session),
) -> list[ConversationUsage]:
    """Return per-conversation totals; cost_micros is null when all rows are unpriced."""
    rows = await usage_repo.aggregate_by_conversation(
        session,
        start_at=start_at,
        end_at=end_at,
        conversation_id=conversation_id,
    )
    return [ConversationUsage(**row) for row in rows]


@router.get(
    "/usage/users",
    response_model=list[UserUsage],
    summary="按用户聚合模型用量",
)
async def usage_by_user(
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
    _admin: User = Depends(rate_limit_admin),
    session: AsyncSession = Depends(get_session),
) -> list[UserUsage]:
    """Return per-user totals with username, cost descending with unpriced users last."""
    rows = await usage_repo.aggregate_by_user(
        session,
        start_at=start_at,
        end_at=end_at,
    )
    return [UserUsage(**row) for row in rows]


@router.get(
    "/usage/daily",
    response_model=list[DailyUsage],
    summary="按 UTC 日期聚合模型用量",
)
async def usage_by_day(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    _admin: User = Depends(rate_limit_admin),
    session: AsyncSession = Depends(get_session),
) -> list[DailyUsage]:
    """Group by UTC calendar date (created_at is stored as timestamptz)."""
    rows = await usage_repo.aggregate_by_day(
        session,
        start_date=start_date,
        end_date=end_date,
    )
    return [DailyUsage(**row) for row in rows]
