"""Per-user weekly model-cost quota.

The quota window follows Beijing time (fixed UTC+8, no IANA database needed)
and starts at Monday 00:00. Only costs that were successfully priced at
collection time count; unpriced calls never block a user.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories import usage as usage_repo
from app.tools.local_time import SHANGHAI_TZ

QUOTA_INTENT = "quota_blocked"
QUOTA_EXCEEDED_REPLY = (
    "本周的智能客服服务额度已用完，下周一会恢复，感谢您的理解。"
)


@dataclass(frozen=True)
class QuotaDecision:
    """Outcome of checking one user's weekly priced-cost budget."""

    blocked: bool
    used_micros: int
    limit_micros: int
    window_start: datetime


def week_start(now: datetime | None = None) -> datetime:
    """Return Monday 00:00 Beijing time for the week containing ``now``.

    A naive datetime is treated as UTC, matching the rest of the codebase.
    The result is timezone-aware and carries the fixed +08:00 offset so the
    value can be serialized directly into an AgentRun trace.
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    local = current.astimezone(SHANGHAI_TZ)
    monday = local - timedelta(days=local.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


async def check_user_quota(
    session: AsyncSession,
    *,
    user_id: int,
    limit_micros: int,
    now: datetime | None = None,
) -> QuotaDecision:
    """Evaluate the user's current-week priced cost.

    ``limit_micros == 0`` disables the guard and avoids a database query, so
    the normal chat path is unchanged when the feature is off.
    """
    window_start = week_start(now)
    if limit_micros <= 0:
        return QuotaDecision(
            blocked=False,
            used_micros=0,
            limit_micros=limit_micros,
            window_start=window_start,
        )

    used_micros = await usage_repo.user_cost_in_window(
        session,
        user_id=user_id,
        start_at=window_start,
    )
    return QuotaDecision(
        blocked=used_micros >= limit_micros,
        used_micros=used_micros,
        limit_micros=limit_micros,
        window_start=window_start,
    )
