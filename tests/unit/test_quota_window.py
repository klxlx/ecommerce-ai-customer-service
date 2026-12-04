"""Unit tests for the Beijing-time weekly quota window."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.services import quota
from app.tools.local_time import SHANGHAI_TZ


def test_week_start_uses_beijing_monday() -> None:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

    start = quota.week_start(now)

    assert start == datetime(2026, 11, 30, 0, 0, tzinfo=SHANGHAI_TZ)
    assert start.utcoffset() == timedelta(hours=8)
    assert start.isoformat().endswith("+08:00")


def test_week_start_rolls_over_at_beijing_midnight() -> None:
    before = datetime(2026, 12, 6, 15, 59, tzinfo=timezone.utc)
    after = datetime(2026, 12, 6, 16, 0, tzinfo=timezone.utc)

    assert quota.week_start(before) == datetime(
        2026, 11, 30, 0, 0, tzinfo=SHANGHAI_TZ
    )
    assert quota.week_start(after) == datetime(
        2026, 12, 7, 0, 0, tzinfo=SHANGHAI_TZ
    )


def test_week_start_treats_naive_input_as_utc() -> None:
    naive = datetime(2026, 12, 5, 12, 0)
    aware = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

    assert quota.week_start(naive) == quota.week_start(aware)


def test_quota_reply_is_customer_safe() -> None:
    reply = quota.QUOTA_EXCEEDED_REPLY

    assert "下周一会恢复" in reply
    assert re.search(r"\d", reply) is None
    assert "micros" not in reply.lower()
    assert "limit" not in reply.lower()
    assert "used" not in reply.lower()


@pytest.mark.anyio
async def test_zero_limit_disables_the_guard_without_a_query() -> None:
    session = AsyncMock()

    decision = await quota.check_user_quota(
        session,
        user_id=7,
        limit_micros=0,
    )

    assert decision.blocked is False
    assert decision.used_micros == 0
    session.execute.assert_not_awaited()
