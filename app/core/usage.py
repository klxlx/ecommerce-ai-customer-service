"""Per-turn collection of real model usage.

The collector is intentionally process-local and context-local: one chat turn
opens it, every provider call inside that turn appends a record, and the chat
service writes the snapshot to ``AgentRun.trace``.  No database schema is
involved and no token count is ever estimated from text length.
"""

from __future__ import annotations

import contextvars
import functools
import inspect
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, TypeVar

_COLLECTOR: contextvars.ContextVar["UsageCollector | None"] = contextvars.ContextVar(
    "model_usage_collector", default=None
)
_PURPOSE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "model_usage_purpose", default="chat"
)

_F = TypeVar("_F", bound=Callable[..., Any])


@dataclass(frozen=True)
class UsageRecord:
    """One provider attempt, successful or failed."""

    provider: str
    model: str
    purpose: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: float | None
    status: str
    usage_missing: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class UsageCollector:
    """Accumulates records for one conversation turn."""

    def __init__(self) -> None:
        self.records: list[UsageRecord] = []

    def add(self, record: UsageRecord) -> None:
        self.records.append(record)

    def trace_payload(self) -> dict[str, Any] | None:
        if not self.records:
            return None
        records = [record.as_dict() for record in self.records]
        totals = {
            "input": sum(
                record.input_tokens
                for record in self.records
                if record.input_tokens is not None
            ),
            "output": sum(
                record.output_tokens
                for record in self.records
                if record.output_tokens is not None
            ),
            "calls": len(records),
        }
        missing = sum(1 for record in self.records if record.usage_missing)
        return {"records": records, "totals": totals, "missing": missing}


def start_collection(settings: Any) -> UsageCollector | None:
    """Start a fresh collector unless the feature switch is off."""
    enabled = bool(getattr(settings, "usage_tracking_enabled", True))
    collector = UsageCollector() if enabled else None
    _COLLECTOR.set(collector)
    _PURPOSE.set("chat")
    return collector


def current_collector() -> UsageCollector | None:
    return _COLLECTOR.get()


def current_trace() -> dict[str, Any] | None:
    collector = _COLLECTOR.get()
    return collector.trace_payload() if collector is not None else None


def current_purpose() -> str:
    return _PURPOSE.get()


@contextmanager
def purpose(name: str) -> Iterator[None]:
    token = _PURPOSE.set(name)
    try:
        yield
    finally:
        _PURPOSE.reset(token)


def with_purpose(name: str) -> Callable[[_F], _F]:
    """Attach a purpose to every provider call made inside a function."""

    def decorator(func: _F) -> _F:
        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                token = _PURPOSE.set(name)
                try:
                    return await func(*args, **kwargs)
                finally:
                    _PURPOSE.reset(token)

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            token = _PURPOSE.set(name)
            try:
                return func(*args, **kwargs)
            finally:
                _PURPOSE.reset(token)

        return sync_wrapper  # type: ignore[return-value]

    return decorator


def record(
    *,
    provider: str,
    model: str,
    purpose_name: str | None = None,
    input_tokens: int | None,
    output_tokens: int | None,
    latency_ms: float | None,
    status: str,
    usage_missing: bool | None = None,
) -> None:
    """Append one attempt when a collector is active; otherwise do nothing."""
    collector = _COLLECTOR.get()
    if collector is None:
        return
    if usage_missing is None:
        usage_missing = input_tokens is None or output_tokens is None
    collector.add(
        UsageRecord(
            provider=provider,
            model=model,
            purpose=purpose_name or _PURPOSE.get(),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=round(latency_ms, 3) if latency_ms is not None else None,
            status=status,
            usage_missing=bool(usage_missing),
        )
    )


def _value(source: Any, *names: str) -> Any:
    if source is None:
        return None
    for name in names:
        if isinstance(source, dict):
            value = source.get(name)
        else:
            value = getattr(source, name, None)
        if value is not None:
            return value
    return None


def chat_tokens(usage: Any) -> tuple[int | None, int | None]:
    """Read prompt/completion tokens from an SDK usage object or dict."""
    if usage is None:
        return None, None
    input_tokens = _value(usage, "prompt_tokens", "input_tokens")
    output_tokens = _value(usage, "completion_tokens", "output_tokens")
    return _as_int(input_tokens), _as_int(output_tokens)


def native_tokens(usage: Any) -> tuple[int | None, int | None]:
    """Read DashScope embedding/rerank usage.

    Native endpoints normally expose only ``total_tokens``; there is no
    generated output, so output is zero when usage exists. If no usage object
    arrives, both values stay null and the record is marked missing.
    """
    if usage is None:
        return None, None
    input_tokens = _value(
        usage, "input_tokens", "prompt_tokens", "total_tokens", "tokens"
    )
    output_tokens = _value(usage, "output_tokens", "completion_tokens")
    parsed_input = _as_int(input_tokens)
    if parsed_input is None:
        return None, None
    parsed_output = _as_int(output_tokens)
    return parsed_input, 0 if parsed_output is None else parsed_output


def stream_tokens(usage: Any) -> tuple[int | None, int | None]:
    return chat_tokens(usage)


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "UsageCollector",
    "UsageRecord",
    "chat_tokens",
    "current_collector",
    "current_purpose",
    "current_trace",
    "native_tokens",
    "purpose",
    "record",
    "start_collection",
    "stream_tokens",
    "with_purpose",
]
