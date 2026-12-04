"""Persistence and read-only aggregation for model usage records.

Amounts are always integer micros (1 CNY = 1_000_000 micros). A record captures
the price that was effective when it was written, so later configuration changes
never rewrite historical cost.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping

from sqlalchemy import Date, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import Conversation, ModelUsageRecord, User

MICROS_PER_CNY = 1_000_000
MICROS_PER_1K_TOKENS = 1_000


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _price_units(raw: Any) -> tuple[int, int] | None:
    """Accept the configured (input, output) pair and reject bad prices."""
    if isinstance(raw, Mapping):
        input_value = raw.get("input_micros_per_1k")
        output_value = raw.get("output_micros_per_1k")
    elif isinstance(raw, (list, tuple)) and len(raw) == 2:
        input_value, output_value = raw
    else:
        return None
    if (
        isinstance(input_value, bool)
        or isinstance(output_value, bool)
        or not isinstance(input_value, int)
        or not isinstance(output_value, int)
        or input_value < 0
        or output_value < 0
    ):
        return None
    return input_value, output_value


def price_snapshot(
    settings: Settings, model: str
) -> tuple[int, int] | None:
    """Return the configured (input, output) units, or None if unpriced."""
    units = _price_units(settings.usage_model_prices.get(model))
    if units is None:
        return None
    return units


def _round_half_up(numerator: int, denominator: int) -> int:
    """Integer rounding so cost never goes through float division."""
    return (numerator + denominator // 2) // denominator


def calculate_cost_micros(
    input_tokens: int | None,
    output_tokens: int | None,
    unit_input_micros_per_1k: int | None,
    unit_output_micros_per_1k: int | None,
) -> int | None:
    """Compute integer micros; any missing token side makes the cost unknown."""
    if (
        input_tokens is None
        or output_tokens is None
        or unit_input_micros_per_1k is None
        or unit_output_micros_per_1k is None
    ):
        return None
    return _round_half_up(
        input_tokens * unit_input_micros_per_1k, MICROS_PER_1K_TOKENS
    ) + _round_half_up(
        output_tokens * unit_output_micros_per_1k, MICROS_PER_1K_TOKENS
    )


def build_usage_row(
    *,
    conversation_id: int,
    agent_run_id: int,
    record: Mapping[str, Any],
    settings: Settings,
) -> ModelUsageRecord:
    model = str(record.get("model") or "")
    input_tokens = _optional_int(record.get("input_tokens"))
    output_tokens = _optional_int(record.get("output_tokens"))
    snapshot = price_snapshot(settings, model)
    price_version = settings.usage_price_version
    if snapshot is None:
        unit_input = None
        unit_output = None
        cost_micros = None
    else:
        unit_input, unit_output = snapshot
        cost_micros = calculate_cost_micros(
            input_tokens,
            output_tokens,
            unit_input,
            unit_output,
        )
    return ModelUsageRecord(
        conversation_id=conversation_id,
        agent_run_id=agent_run_id,
        provider=str(record.get("provider") or ""),
        model=model,
        purpose=str(record.get("purpose") or "chat"),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=_optional_float(record.get("latency_ms")),
        status=str(record.get("status") or "unknown"),
        usage_missing=bool(record.get("usage_missing")),
        unit_input_micros_per_1k=unit_input,
        unit_output_micros_per_1k=unit_output,
        cost_micros=cost_micros,
        price_version=price_version,
    )


async def insert_usage_records(
    session: AsyncSession,
    *,
    conversation_id: int,
    agent_run_id: int,
    records: list[Mapping[str, Any]],
    settings: Settings,
) -> int:
    """Bulk-insert one agent run's usage rows; the caller owns the transaction."""
    rows = [
        build_usage_row(
            conversation_id=conversation_id,
            agent_run_id=agent_run_id,
            record=record,
            settings=settings,
        )
        for record in records
    ]
    if not rows:
        return 0
    session.add_all(rows)
    await session.flush()
    return len(rows)


def _aggregate_columns():
    return (
        func.count().label("calls"),
        func.coalesce(func.sum(ModelUsageRecord.input_tokens), 0).label(
            "input_tokens"
        ),
        func.coalesce(func.sum(ModelUsageRecord.output_tokens), 0).label(
            "output_tokens"
        ),
        func.sum(ModelUsageRecord.cost_micros).label("cost_micros"),
        func.count()
        .filter(ModelUsageRecord.usage_missing.is_(True))
        .label("missing_calls"),
        func.count()
        .filter(
            or_(
                ModelUsageRecord.unit_input_micros_per_1k.is_(None),
                ModelUsageRecord.unit_output_micros_per_1k.is_(None),
            )
        )
        .label("unpriced_calls"),
    )


def _normalize_aggregate(row: Mapping[str, Any]) -> dict[str, Any]:
    cost = row["cost_micros"]
    return {
        "calls": int(row["calls"] or 0),
        "input_tokens": int(row["input_tokens"] or 0),
        "output_tokens": int(row["output_tokens"] or 0),
        "cost_micros": int(cost) if cost is not None else None,
        "missing_calls": int(row["missing_calls"] or 0),
        "unpriced_calls": int(row["unpriced_calls"] or 0),
    }


async def aggregate_by_conversation(
    session: AsyncSession,
    *,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    conversation_id: int | None = None,
) -> list[dict[str, Any]]:
    statement = select(
        ModelUsageRecord.conversation_id,
        *_aggregate_columns(),
    )
    if conversation_id is not None:
        statement = statement.where(
            ModelUsageRecord.conversation_id == conversation_id
        )
    if start_at is not None:
        statement = statement.where(ModelUsageRecord.created_at >= start_at)
    if end_at is not None:
        statement = statement.where(ModelUsageRecord.created_at <= end_at)
    statement = statement.group_by(ModelUsageRecord.conversation_id).order_by(
        ModelUsageRecord.conversation_id
    )
    rows = (await session.execute(statement)).mappings().all()
    return [
        {"conversation_id": int(row["conversation_id"]), **_normalize_aggregate(row)}
        for row in rows
    ]


async def user_cost_in_window(
    session: AsyncSession,
    *,
    user_id: int,
    start_at: datetime,
) -> int:
    """Return priced model cost for one user since ``start_at``.

    Unpriced rows (``cost_micros is NULL``) are ignored so a missing price
    cannot silently consume a user's quota. The aggregate columns are shared
    with the admin views to keep the cost definition identical.
    """
    statement = (
        select(*_aggregate_columns())
        .join(Conversation, Conversation.id == ModelUsageRecord.conversation_id)
        .where(Conversation.user_id == user_id)
        .where(ModelUsageRecord.created_at >= start_at)
        .where(ModelUsageRecord.cost_micros.is_not(None))
    )
    row = (await session.execute(statement)).mappings().one()
    cost = row["cost_micros"]
    return int(cost) if cost is not None else 0


async def aggregate_by_user(
    session: AsyncSession,
    *,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Aggregate usage per user, ordered by cost descending with NULL last."""
    statement = (
        select(
            Conversation.user_id,
            User.username,
            *_aggregate_columns(),
        )
        .join(Conversation, Conversation.id == ModelUsageRecord.conversation_id)
        .join(User, User.id == Conversation.user_id)
    )
    if start_at is not None:
        statement = statement.where(ModelUsageRecord.created_at >= start_at)
    if end_at is not None:
        statement = statement.where(ModelUsageRecord.created_at <= end_at)
    statement = statement.group_by(Conversation.user_id, User.username)
    rows = (await session.execute(statement)).mappings().all()
    aggregates = [
        {
            "user_id": int(row["user_id"]),
            "username": row["username"],
            **_normalize_aggregate(row),
        }
        for row in rows
    ]
    return sorted(
        aggregates,
        key=lambda item: (
            item["cost_micros"] is None,
            -(item["cost_micros"] or 0),
            item["user_id"],
        ),
    )


def _utc_date():
    return cast(func.timezone("UTC", ModelUsageRecord.created_at), Date)


def _utc_day_start(value: date) -> datetime:
    return datetime.combine(value, time.min, tzinfo=timezone.utc)


async def aggregate_by_day(
    session: AsyncSession,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[dict[str, Any]]:
    day = _utc_date().label("date")
    statement = select(day, *_aggregate_columns())
    # Filter on the raw timestamptz column so the created_at index stays usable;
    # casting it to a UTC date inside WHERE would force a sequential scan.
    if start_date is not None:
        statement = statement.where(
            ModelUsageRecord.created_at >= _utc_day_start(start_date)
        )
    if end_date is not None:
        statement = statement.where(
            ModelUsageRecord.created_at
            < _utc_day_start(end_date + timedelta(days=1))
        )
    statement = statement.group_by(day).order_by(day)
    rows = (await session.execute(statement)).mappings().all()
    return [
        {"date": row["date"], **_normalize_aggregate(row)} for row in rows
    ]
