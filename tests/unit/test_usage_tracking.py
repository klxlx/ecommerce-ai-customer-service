"""Tests for per-turn model usage collection (STEP-07)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core import usage as usage_service
from app.core.config import Settings
from app.core.errors import ProviderTimeoutError
from app.core.resilience import ResiliencePolicy
from app.graph import tool_planner
from app.graph.nodes import _complete_answer
from app.graph.router import _complete_router
from app.graph.tool_planner import run_order_tool_loop
from app.providers.chat import OpenAICompatChat
from app.rag.embeddings import DashScopeEmbeddings
from app.rag.rerank import DashScopeReranker
from app.services.sentinel import check_answer

USAGE_KEYS = {
    "provider",
    "model",
    "purpose",
    "input_tokens",
    "output_tokens",
    "latency_ms",
    "status",
    "usage_missing",
}


@pytest.fixture(autouse=True)
def _reset_usage_collector():
    usage_service.start_collection(
        SimpleNamespace(usage_tracking_enabled=False)
    )
    yield
    usage_service.start_collection(
        SimpleNamespace(usage_tracking_enabled=False)
    )


def _settings(**overrides) -> Settings:
    values = {
        "chat_api_key": "test-key",
        "dashscope_api_key": "test-key",
        "chat_model": "fake-chat",
        "embedding_model": "fake-embedding",
        "rerank_model": "fake-rerank",
        "embedding_dimension": 2,
        "provider_max_retries": 1,
        "provider_retry_backoff_seconds": 0.0,
        "chat_attempt_timeout_seconds": 1.0,
        "chat_total_budget_seconds": 5.0,
        "usage_tracking_enabled": True,
    }
    values.update(overrides)
    return Settings(**values)


def _policy(max_retries: int = 0) -> ResiliencePolicy:
    return ResiliencePolicy(
        attempt_timeout_seconds=1.0,
        total_budget_seconds=5.0,
        max_retries=max_retries,
        backoff_seconds=0.0,
    )


def _completion(
    content: str,
    input_tokens: int = 11,
    output_tokens: int = 7,
    *,
    tool_calls: list | None = None,
):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=content,
                    tool_calls=tool_calls or [],
                ),
                finish_reason="stop",
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=input_tokens,
            completion_tokens=output_tokens,
        ),
    )


class _FakeCompletions:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        result = self.handler(kwargs)
        if hasattr(result, "__await__"):
            return await result
        return result


class _FakeClient:
    api_key = "test-key"

    def __init__(self, handler):
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))


class _FakeStream:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self._index = 0
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._index >= len(self.chunks):
            raise StopAsyncIteration
        chunk = self.chunks[self._index]
        self._index += 1
        return chunk

    async def close(self):
        self.closed = True


def _chunk(content: str | None = None, usage=None):
    choices = (
        [SimpleNamespace(delta=SimpleNamespace(content=content))]
        if content is not None
        else []
    )
    return SimpleNamespace(choices=choices, usage=usage)


@pytest.mark.anyio
async def test_non_stream_success_records_exact_tokens():
    settings = _settings()
    usage_service.start_collection(settings)
    client = _FakeClient(lambda kwargs: _completion("你好", 11, 7))
    provider = OpenAICompatChat(settings, client=client, policy=_policy())

    with usage_service.purpose("answer"):
        answer = await provider.complete([{"role": "user", "content": "hi"}])

    assert answer == "你好"
    payload = usage_service.current_trace()
    assert payload is not None
    assert len(payload["records"]) == 1
    record = payload["records"][0]
    assert record["purpose"] == "answer"
    assert record["provider"] == "chat"
    assert record["model"] == "fake-chat"
    assert record["input_tokens"] == 11
    assert record["output_tokens"] == 7
    assert record["status"] == "success"
    assert record["usage_missing"] is False


@pytest.mark.anyio
async def test_stream_with_final_usage_chunk_records_tokens():
    settings = _settings()
    usage_service.start_collection(settings)
    usage = SimpleNamespace(prompt_tokens=8, completion_tokens=4)
    client = _FakeClient(
        lambda kwargs: _FakeStream(
            [_chunk("你"), _chunk("好"), _chunk(None, usage)]
        )
    )
    provider = OpenAICompatChat(settings, client=client, policy=_policy())

    with usage_service.purpose("answer"):
        parts = [
            delta
            async for delta in provider.stream(
                [{"role": "user", "content": "hi"}]
            )
        ]

    assert "".join(parts) == "你好"
    payload = usage_service.current_trace()
    assert payload is not None
    assert len(payload["records"]) == 1
    record = payload["records"][0]
    assert record["input_tokens"] == 8
    assert record["output_tokens"] == 4
    assert record["usage_missing"] is False
    assert record["status"] == "success"


@pytest.mark.anyio
async def test_stream_without_usage_records_null_and_never_estimates():
    settings = _settings()
    usage_service.start_collection(settings)
    client = _FakeClient(
        lambda kwargs: _FakeStream([_chunk("答"), _chunk("案")])
    )
    provider = OpenAICompatChat(settings, client=client, policy=_policy())

    with usage_service.purpose("answer"):
        answer = "".join(
            [
                delta
                async for delta in provider.stream(
                    [{"role": "user", "content": "hi"}]
                )
            ]
        )

    assert answer == "答案"
    payload = usage_service.current_trace()
    assert payload is not None
    record = payload["records"][0]
    assert set(record) == USAGE_KEYS
    assert record["input_tokens"] is None
    assert record["output_tokens"] is None
    assert record["usage_missing"] is True
    assert not any(
        "estimate" in key or "char" in key for key in record
    )


@pytest.mark.anyio
async def test_stream_include_usage_rejection_falls_back_once():
    settings = _settings()
    usage_service.start_collection(settings)

    def handler(kwargs: dict):
        if kwargs.get("stream_options"):
            raise RuntimeError("include_usage is not supported")
        return _FakeStream([_chunk("正常回答")])

    client = _FakeClient(handler)
    provider = OpenAICompatChat(settings, client=client, policy=_policy())

    with usage_service.purpose("answer"):
        answer = "".join(
            [
                delta
                async for delta in provider.stream(
                    [{"role": "user", "content": "hi"}]
                )
            ]
        )

    assert answer == "正常回答"
    assert len(client.chat.completions.calls) == 2
    assert "stream_options" in client.chat.completions.calls[0]
    assert "stream_options" not in client.chat.completions.calls[1]
    payload = usage_service.current_trace()
    assert payload is not None
    assert [record["status"] for record in payload["records"]] == [
        "error",
        "success",
    ]
    assert all(record["usage_missing"] for record in payload["records"])


@pytest.mark.anyio
async def test_retry_records_each_attempt_with_error_then_success():
    settings = _settings()
    usage_service.start_collection(settings)
    attempts = 0

    def handler(kwargs: dict):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ProviderTimeoutError("chat", "first attempt timed out")
        return _completion("ok", 5, 3)

    provider = OpenAICompatChat(
        settings, client=_FakeClient(handler), policy=_policy(max_retries=1)
    )

    with usage_service.purpose("answer"):
        answer = await provider.complete([{"role": "user", "content": "hi"}])

    assert answer == "ok"
    assert attempts == 2
    payload = usage_service.current_trace()
    assert payload is not None
    assert [record["status"] for record in payload["records"]] == [
        "error",
        "success",
    ]
    assert payload["records"][0]["input_tokens"] is None
    assert payload["records"][1]["input_tokens"] == 5


class _PurposeChat:
    async def complete(self, messages, model=None):
        usage_service.record(
            provider="chat",
            model=model or "purpose-chat",
            input_tokens=1,
            output_tokens=1,
            latency_ms=1.0,
            status="success",
        )
        return '{"supported": true, "policy_risk": false, "unsupported_claims": [], "reason": ""}'

    async def complete_with_tools(
        self, messages, tools, model=None, tool_choice="auto"
    ):
        usage_service.record(
            provider="chat",
            model=model or "purpose-chat",
            input_tokens=1,
            output_tokens=1,
            latency_ms=1.0,
            status="success",
        )
        return SimpleNamespace(tool_calls=[])


@pytest.mark.anyio
async def test_purpose_is_set_for_router_planner_sentinel_and_answer(
    monkeypatch,
):
    settings = _settings()
    usage_service.start_collection(settings)
    chat = _PurposeChat()

    await _complete_router(chat, [], None)

    monkeypatch.setattr(
        tool_planner,
        "tools_for_intent",
        lambda intent, settings: [SimpleNamespace(name="order_detail")],
    )
    monkeypatch.setattr(
        tool_planner, "public_tool_specs", lambda tools: []
    )
    await run_order_tool_loop(
        chat=chat,
        settings=SimpleNamespace(fc_max_steps=1),
        messages=[],
        session=None,
        user_id=1,
    )

    container = SimpleNamespace(
        settings=SimpleNamespace(
            sentinel_enabled=True,
            sentinel_model_name="fake-sentinel",
            sentinel_timeout_seconds=1.0,
            sentinel_max_context_chars=100,
        ),
        chat=chat,
    )
    await check_answer(
        container,
        question="你好",
        answer="您好，很高兴为您服务。",
        intent="policy_knowledge",
        sources=[],
        tool_evidence={},
    )

    await _complete_answer(
        {"chat": chat, "stream": None},
        [{"role": "user", "content": "hi"}],
    )

    payload = usage_service.current_trace()
    assert payload is not None
    purposes = [record["purpose"] for record in payload["records"]]
    assert purposes == ["router", "tool_planner", "sentinel", "answer"]


class _FakeHTTPResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class _FakeHTTP:
    def __init__(self):
        self.calls: list[dict] = []

    async def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if "embeddings" in url:
            return _FakeHTTPResponse(
                {
                    "output": {
                        "embeddings": [
                            {"text_index": 0, "embedding": [0.1, 0.2]}
                        ]
                    },
                    "usage": {"total_tokens": 13},
                }
            )
        return _FakeHTTPResponse(
            {
                "output": {
                    "results": [
                        {"index": 0, "relevance_score": 0.9},
                    ]
                },
                "usage": {"total_tokens": 9},
            }
        )


@pytest.mark.anyio
async def test_embedding_query_and_rerank_record_native_usage():
    settings = _settings()
    usage_service.start_collection(settings)
    http = _FakeHTTP()
    embeddings = DashScopeEmbeddings(
        settings, client=http, policy=_policy(max_retries=0)
    )
    reranker = DashScopeReranker(
        settings, client=http, policy=_policy(max_retries=0)
    )

    await embeddings.embed_query("你好")
    await reranker.rerank("你好", ["a", "b"], top_n=1)

    payload = usage_service.current_trace()
    assert payload is not None
    assert len(payload["records"]) == 2
    embedding_record, rerank_record = payload["records"]
    assert embedding_record["purpose"] == "embedding_query"
    assert embedding_record["input_tokens"] == 13
    assert embedding_record["output_tokens"] == 0
    assert embedding_record["provider"] == "embedding"
    assert rerank_record["purpose"] == "rerank"
    assert rerank_record["input_tokens"] == 9
    assert rerank_record["output_tokens"] == 0
    assert rerank_record["provider"] == "rerank"


@pytest.mark.anyio
async def test_totals_are_summed_from_records():
    settings = _settings()
    usage_service.start_collection(settings)
    calls = 0

    def handler(kwargs: dict):
        nonlocal calls
        calls += 1
        return _completion("ok", 4 if calls == 1 else 6, 2 if calls == 1 else 3)

    provider = OpenAICompatChat(
        settings, client=_FakeClient(handler), policy=_policy()
    )
    await provider.complete([{"role": "user", "content": "one"}])
    await provider.complete([{"role": "user", "content": "two"}])

    payload = usage_service.current_trace()
    assert payload is not None
    records = payload["records"]
    assert payload["totals"]["calls"] == len(records) == 2
    assert payload["totals"]["input"] == sum(
        record["input_tokens"] for record in records
    )
    assert payload["totals"]["output"] == sum(
        record["output_tokens"] for record in records
    )
    assert payload["missing"] == 0


@pytest.mark.anyio
async def test_switch_off_keeps_answer_and_emits_no_usage_trace():
    off_settings = _settings(usage_tracking_enabled=False)
    usage_service.start_collection(off_settings)
    off_client = _FakeClient(lambda kwargs: _completion("一致回答", 11, 7))
    off_provider = OpenAICompatChat(
        off_settings, client=off_client, policy=_policy()
    )
    off_answer = await off_provider.complete(
        [{"role": "user", "content": "hi"}]
    )
    assert off_answer == "一致回答"
    assert usage_service.current_trace() is None

    on_settings = _settings(usage_tracking_enabled=True)
    usage_service.start_collection(on_settings)
    on_client = _FakeClient(lambda kwargs: _completion("一致回答", 11, 7))
    on_provider = OpenAICompatChat(
        on_settings, client=on_client, policy=_policy()
    )
    on_answer = await on_provider.complete(
        [{"role": "user", "content": "hi"}]
    )

    assert on_answer == off_answer
    assert usage_service.current_trace() is not None
