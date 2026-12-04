"""OpenAI-compatible chat provider."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Protocol

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    OpenAIError,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)

from app.core.config import Settings
from app.core import usage as usage_service
from app.core.errors import (
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderError,
    ProviderInvalidRequestError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from app.core.metrics import MetricsRegistry
from app.core.resilience import (
    ResiliencePolicy,
    execute_with_resilience,
)


@dataclass
class ChatToolCall:
    """One normalized function-call item from the provider."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""


@dataclass
class ChatToolResponse:
    """Content plus tool calls returned by a tool-enabled completion."""

    content: str = ""
    tool_calls: list[ChatToolCall] = field(default_factory=list)
    finish_reason: str = ""


class ChatProvider(Protocol):
    async def complete(
        self,
        messages: list[dict],
        model: str | None = None,
    ) -> str: ...

    async def complete_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        model: str | None = None,
        tool_choice: str | dict = "auto",
    ) -> ChatToolResponse: ...

    def stream(
        self,
        messages: list[dict],
        model: str | None = None,
    ) -> AsyncIterator[str]: ...


class OpenAICompatChat:
    """Chat completion against any OpenAI-compatible endpoint."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: AsyncOpenAI | None = None,
        metrics: MetricsRegistry | None = None,
        policy: ResiliencePolicy | None = None,
    ) -> None:
        self._settings = settings
        self._model = settings.chat_model
        self._metrics = metrics
        self._policy = policy or ResiliencePolicy(
            attempt_timeout_seconds=settings.chat_attempt_timeout_seconds,
            total_budget_seconds=settings.chat_total_budget_seconds,
            max_retries=settings.provider_max_retries,
            backoff_seconds=settings.provider_retry_backoff_seconds,
        )
        self._client = (
            client
            if client is not None
            else AsyncOpenAI(
                base_url=settings.chat_base_url,
                api_key=settings.chat_api_key or "not-configured",
                max_retries=0,
            )
        )
        client_key = str(getattr(client, "api_key", "") or "")
        self._configured = bool(settings.chat_api_key) or (
            client is not None and bool(client_key)
        )

    @property
    def stream_policy(self) -> ResiliencePolicy:
        """Expose the same bounded retry policy used by completions."""
        return self._policy

    async def complete(
        self,
        messages: list[dict],
        model: str | None = None,
    ) -> str:
        async def operation() -> str:
            if not self._configured:
                raise ProviderAuthenticationError(
                    "chat", "CHAT_API_KEY is not configured"
                )
            started = perf_counter()
            try:
                resp = await self._client.chat.completions.create(
                    model=model or self._model,
                    messages=messages,
                    temperature=0.2,
                )
            except asyncio.CancelledError:
                usage_service.record(
                    provider="chat",
                    model=model or self._model,
                    input_tokens=None,
                    output_tokens=None,
                    latency_ms=(perf_counter() - started) * 1000,
                    status="error",
                )
                raise
            except Exception as exc:
                usage_service.record(
                    provider="chat",
                    model=model or self._model,
                    input_tokens=None,
                    output_tokens=None,
                    latency_ms=(perf_counter() - started) * 1000,
                    status="error",
                )
                if isinstance(exc, OpenAIError):
                    raise _map_openai_error(exc) from exc
                raise
            if not resp.choices:
                usage_service.record(
                    provider="chat",
                    model=model or self._model,
                    input_tokens=None,
                    output_tokens=None,
                    latency_ms=(perf_counter() - started) * 1000,
                    status="error",
                )
                raise ProviderInvalidRequestError(
                    "chat", "provider returned no completion choices"
                )
            input_tokens, output_tokens = usage_service.chat_tokens(
                getattr(resp, "usage", None)
            )
            usage_service.record(
                provider="chat",
                model=model or self._model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                latency_ms=(perf_counter() - started) * 1000,
                status="success",
            )
            return (resp.choices[0].message.content or "").strip()

        return await execute_with_resilience(
            provider="chat",
            operation=operation,
            policy=self._policy,
            metrics=self._metrics,
        )

    async def complete_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        model: str | None = None,
        tool_choice: str | dict = "auto",
    ) -> ChatToolResponse:
        """Return normalized function calls without executing anything."""

        async def operation() -> ChatToolResponse:
            if not self._configured:
                raise ProviderAuthenticationError(
                    "chat", "CHAT_API_KEY is not configured"
                )
            started = perf_counter()
            try:
                resp = await self._client.chat.completions.create(
                    model=model or self._model,
                    messages=messages,
                    temperature=0.0,
                    tools=tools,
                    tool_choice=tool_choice,
                )
            except asyncio.CancelledError:
                usage_service.record(
                    provider="chat",
                    model=model or self._model,
                    input_tokens=None,
                    output_tokens=None,
                    latency_ms=(perf_counter() - started) * 1000,
                    status="error",
                )
                raise
            except Exception as exc:
                usage_service.record(
                    provider="chat",
                    model=model or self._model,
                    input_tokens=None,
                    output_tokens=None,
                    latency_ms=(perf_counter() - started) * 1000,
                    status="error",
                )
                if isinstance(exc, OpenAIError):
                    raise _map_openai_error(exc) from exc
                raise
            if not resp.choices:
                usage_service.record(
                    provider="chat",
                    model=model or self._model,
                    input_tokens=None,
                    output_tokens=None,
                    latency_ms=(perf_counter() - started) * 1000,
                    status="error",
                )
                raise ProviderInvalidRequestError(
                    "chat", "provider returned no completion choices"
                )
            input_tokens, output_tokens = usage_service.chat_tokens(
                getattr(resp, "usage", None)
            )
            usage_service.record(
                provider="chat",
                model=model or self._model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                latency_ms=(perf_counter() - started) * 1000,
                status="success",
            )
            message = resp.choices[0].message
            tool_calls: list[ChatToolCall] = []
            for call in message.tool_calls or []:
                raw_arguments = call.function.arguments or "{}"
                try:
                    parsed = json.loads(raw_arguments)
                except json.JSONDecodeError:
                    parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {}
                tool_calls.append(
                    ChatToolCall(
                        id=call.id,
                        name=call.function.name,
                        arguments=parsed,
                        raw_arguments=raw_arguments,
                    )
                )
            return ChatToolResponse(
                content=(message.content or "").strip(),
                tool_calls=tool_calls,
                finish_reason=resp.choices[0].finish_reason or "",
            )

        return await execute_with_resilience(
            provider="chat",
            operation=operation,
            policy=self._policy,
            metrics=self._metrics,
        )

    async def stream(
        self,
        messages: list[dict],
        model: str | None = None,
    ) -> AsyncIterator[str]:
        """Yield content deltas from the provider's streaming endpoint."""
        if not self._configured:
            raise ProviderAuthenticationError(
                "chat", "CHAT_API_KEY is not configured"
            )
        stream = None
        started = perf_counter()
        attempt_recorded = False
        stream_usage: Any = None

        def record_attempt(status: str, usage_payload: Any = None) -> None:
            nonlocal attempt_recorded
            if attempt_recorded:
                return
            attempt_recorded = True
            input_tokens, output_tokens = usage_service.stream_tokens(
                usage_payload
            )
            usage_service.record(
                provider="chat",
                model=model or self._model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                latency_ms=(perf_counter() - started) * 1000,
                status=status,
            )

        try:
            try:
                stream = await self._client.chat.completions.create(
                    model=model or self._model,
                    messages=messages,
                    temperature=0.2,
                    stream=True,
                    stream_options={"include_usage": True},
                )
            except Exception as exc:
                if _is_include_usage_rejection(exc):
                    record_attempt("error")
                    attempt_recorded = False
                    try:
                        stream = await self._client.chat.completions.create(
                            model=model or self._model,
                            messages=messages,
                            temperature=0.2,
                            stream=True,
                        )
                    except Exception as retry_exc:
                        record_attempt("error")
                        if isinstance(retry_exc, OpenAIError):
                            raise _map_openai_error(retry_exc) from retry_exc
                        raise
                else:
                    record_attempt("error")
                    if isinstance(exc, OpenAIError):
                        raise _map_openai_error(exc) from exc
                    raise
            iterator = stream.__aiter__()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self._policy.total_budget_seconds
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise ProviderTimeoutError(
                        "chat", "stream total budget exceeded"
                    )
                timeout = min(
                    self._policy.attempt_timeout_seconds,
                    remaining,
                )
                try:
                    async with asyncio.timeout(timeout):
                        chunk = await iterator.__anext__()
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    raise ProviderTimeoutError(
                        "chat", "stream idle timeout"
                    ) from exc
                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is not None:
                    stream_usage = chunk_usage
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta.content
                if delta:
                    yield delta
        except asyncio.CancelledError:
            record_attempt("error")
            raise
        except Exception as exc:
            record_attempt("error")
            if isinstance(exc, OpenAIError):
                raise _map_openai_error(exc) from exc
            raise
        else:
            record_attempt("success", stream_usage)
        finally:
            # A consumer may stop early (for example at ``max_chars``) before
            # the stream is exhausted; the provider call still happened.
            if not attempt_recorded:
                record_attempt("success", stream_usage)
            if stream is not None:
                close = getattr(stream, "close", None)
                if callable(close):
                    try:
                        await close()
                    except Exception:
                        pass


def _is_include_usage_rejection(error: Exception) -> bool:
    """Identify the one fallback we allow: server rejects stream_options."""
    if isinstance(error, (BadRequestError, UnprocessableEntityError)):
        return True
    text = str(error).lower()
    return any(
        marker in text
        for marker in (
            "stream_options",
            "include_usage",
            "stream options",
            "unsupported parameter",
            "unrecognized request argument",
        )
    )


def _map_openai_error(error: OpenAIError) -> ProviderError:
    """Map SDK errors without exposing provider response bodies."""
    if isinstance(error, APITimeoutError):
        return ProviderTimeoutError("chat", str(error))
    if isinstance(error, (AuthenticationError, PermissionDeniedError)):
        return ProviderAuthenticationError("chat", str(error))
    if isinstance(error, RateLimitError):
        return ProviderRateLimitError("chat", str(error))
    if isinstance(error, (BadRequestError, UnprocessableEntityError)):
        return ProviderInvalidRequestError("chat", str(error))
    if isinstance(error, (InternalServerError, APIConnectionError)):
        return ProviderConnectionError("chat", str(error))
    if isinstance(error, APIStatusError):
        if error.status_code in {401, 403}:
            return ProviderAuthenticationError("chat", str(error))
        if error.status_code == 429:
            return ProviderRateLimitError("chat", str(error))
        if error.status_code >= 500:
            return ProviderConnectionError("chat", str(error))
        return ProviderInvalidRequestError("chat", str(error))
    return ProviderConnectionError("chat", str(error))
