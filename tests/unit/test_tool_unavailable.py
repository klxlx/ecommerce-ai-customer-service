"""Tool-layer database outages use one shared unavailable wording."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import OperationalError

from app.graph import nodes
from app.graph.state import AgentState
from app.rag.retriever import RetrievalOutcome
from app.schemas.orders import OrderFact
from tests.fakes import FakeChat


def _db_error() -> OperationalError:
    return OperationalError(
        "SELECT 1", {}, Exception("server closed the connection unexpectedly")
    )


def _order() -> OrderFact:
    return OrderFact(
        order_no="A1",
        status="已签收",
        total_amount=Decimal("10.00"),
        created_at=datetime(2026, 1, 1, 10, 0, 0),
        items=[],
        logistics=[],
    )


def _state(**overrides) -> AgentState:
    base: AgentState = {
        "user_message": "查询订单",
        "user_id": 1,
        "history": [],
        "slots": {},
        "sources": [],
        "tool_evidence": {},
        "chit_chat_streak": 0,
        "clarification_attempts": 0,
        "chat": FakeChat(""),
        "session": None,
        "providers": None,
    }
    base.update(overrides)
    return base


def _assert_unavailable(result: dict, tool_key: str) -> None:
    assert result["intent"] == "handoff"
    assert "查询服务暂时不可用" in result["answer"]
    assert "暂时找不到" not in result["answer"]
    assert result["handoff"]["reason"] == "查询服务暂时不可用，已转人工"
    assert result["tool_evidence"][tool_key] == {
        "status": "unavailable",
        "reason": "db_unavailable",
    }


def _assert_non_connection(result: dict) -> None:
    assert result["intent"] == "handoff"
    assert result["answer"] == nodes.KNOWLEDGE_GAP_REPLY
    assert result["handoff"]["reason"] == "工具查询失败"
    for value in result.get("tool_evidence", {}).values():
        if isinstance(value, dict):
            assert value.get("reason") != "db_unavailable"


@pytest.mark.anyio
async def test_order_tool_db_connection_failure_uses_query_service_unavailable(
    monkeypatch,
):
    async def broken_order(*args, **kwargs):
        raise _db_error()

    monkeypatch.setattr(nodes, "get_order_and_logistics", broken_order)
    result = await nodes.order_node(_state(slots={"order_no": "A1"}))
    _assert_unavailable(result, "order")


@pytest.mark.anyio
async def test_order_tool_non_connection_failure_keeps_knowledge_gap(monkeypatch):
    async def broken_order(*args, **kwargs):
        raise RuntimeError("code defect, not a database outage")

    monkeypatch.setattr(nodes, "get_order_and_logistics", broken_order)
    result = await nodes.order_node(_state(slots={"order_no": "A1"}))
    _assert_non_connection(result)


@pytest.mark.anyio
async def test_order_list_db_connection_failure_uses_query_service_unavailable(
    monkeypatch,
):
    async def broken_list(*args, **kwargs):
        raise _db_error()

    monkeypatch.setattr(nodes, "list_owned_orders", broken_list)
    result = await nodes.order_node(_state(slots={"query_scope": "list"}))
    _assert_unavailable(result, "orders")


@pytest.mark.anyio
async def test_catalog_tool_db_connection_failure_uses_query_service_unavailable(
    monkeypatch,
):
    async def broken_catalog(*args, **kwargs):
        raise _db_error()

    monkeypatch.setattr(nodes, "get_product_price_stock", broken_catalog)
    result = await nodes.catalog_node(_state(slots={"product": "耳机"}))
    _assert_unavailable(result, "product")


@pytest.mark.anyio
async def test_catalog_tool_non_connection_failure_keeps_knowledge_gap(monkeypatch):
    async def broken_catalog(*args, **kwargs):
        raise RuntimeError("code defect, not a database outage")

    monkeypatch.setattr(nodes, "get_product_price_stock", broken_catalog)
    result = await nodes.catalog_node(_state(slots={"product": "耳机"}))
    _assert_non_connection(result)


@pytest.mark.anyio
async def test_after_sale_tool_db_connection_failure_uses_query_service_unavailable(
    monkeypatch,
):
    async def order_ok(*args, **kwargs):
        return _order()

    async def broken_after_sale(*args, **kwargs):
        raise _db_error()

    monkeypatch.setattr(nodes, "get_order_and_logistics", order_ok)
    monkeypatch.setattr(nodes, "lookup_after_sales", broken_after_sale)
    result = await nodes.after_sale_node(
        _state(
            slots={
                "order_no": "A1",
                "after_sale_action": "progress",
                "service_type": "退款",
            }
        )
    )
    _assert_unavailable(result, "after_sale")
    assert result["tool_evidence"]["order"]["order_no"] == "A1"
    assert result["after_sale_context"]["status"] == "query_error"


@pytest.mark.anyio
async def test_after_sale_order_fetch_db_failure_uses_query_service_unavailable(
    monkeypatch,
):
    async def broken_order(*args, **kwargs):
        raise _db_error()

    monkeypatch.setattr(nodes, "get_order_and_logistics", broken_order)
    result = await nodes.after_sale_node(
        _state(
            slots={
                "order_no": "A1",
                "after_sale_action": "progress",
                "service_type": "退款",
            }
        )
    )
    _assert_unavailable(result, "order")
    assert result["after_sale_context"]["status"] == "query_error"


@pytest.mark.anyio
async def test_after_sale_tool_non_connection_failure_keeps_knowledge_gap(
    monkeypatch,
):
    async def order_ok(*args, **kwargs):
        return _order()

    async def broken_after_sale(*args, **kwargs):
        raise RuntimeError("code defect, not a database outage")

    monkeypatch.setattr(nodes, "get_order_and_logistics", order_ok)
    monkeypatch.setattr(nodes, "lookup_after_sales", broken_after_sale)
    result = await nodes.after_sale_node(
        _state(
            slots={
                "order_no": "A1",
                "after_sale_action": "progress",
                "service_type": "退款",
            }
        )
    )
    _assert_non_connection(result)
    assert result["after_sale_context"]["status"] == "query_error"


@pytest.mark.anyio
async def test_three_service_unavailable_paths_have_distinct_reason_or_evidence(
    monkeypatch,
):
    async def knowledge_down(*args, **kwargs):
        return RetrievalOutcome(
            retrieval_mode="unavailable", degraded_reason="db_unavailable"
        )

    async def order_down(*args, **kwargs):
        raise _db_error()

    async def catalog_down(*args, **kwargs):
        raise _db_error()

    monkeypatch.setattr(nodes, "retrieve_knowledge", knowledge_down)
    monkeypatch.setattr(nodes, "get_order_and_logistics", order_down)
    monkeypatch.setattr(nodes, "get_product_price_stock", catalog_down)

    knowledge = await nodes.knowledge_node(_state(intent="policy_knowledge"))
    order = await nodes.order_node(_state(slots={"order_no": "A1"}))
    catalog = await nodes.catalog_node(_state(slots={"product": "耳机"}))

    reasons = {
        knowledge["handoff"]["reason"],
        order["handoff"]["reason"],
        catalog["handoff"]["reason"],
    }
    assert knowledge["handoff"]["reason"] == "知识检索服务不可用，已转人工"
    assert order["handoff"]["reason"] == "查询服务暂时不可用，已转人工"
    assert catalog["handoff"]["reason"] == "查询服务暂时不可用，已转人工"
    assert len(reasons) == 2
    assert "knowledge" in knowledge["tool_evidence"]
    assert "order" in order["tool_evidence"]
    assert "product" in catalog["tool_evidence"]
    assert set(order["tool_evidence"]) != set(catalog["tool_evidence"])
