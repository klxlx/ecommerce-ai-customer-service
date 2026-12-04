"""LangGraph node implementations.

Nodes read runtime dependencies (``session``, ``chat``, ``providers``) from the
state so they can be unit-tested with fakes. Dynamic facts are answered from
deterministic templates built on SQL tool results, never from the LLM.
"""

from __future__ import annotations

import asyncio
import json
import re
from decimal import Decimal, InvalidOperation

from app.context.builder import (
    attach_retrieval_audit,
    context_engine_enabled,
    retrieval_audit,
)
from app.core import usage as usage_service
from app.core.errors import ProviderError
from app.core.resilience import ResiliencePolicy, execute_stream_with_resilience
from app.core.states import (
    KNOWLEDGE_RETRIEVAL_UNAVAILABLE_REASON,
    QUERY_SERVICE_UNAVAILABLE_REPLY,
)
from app.db.repositories.rag import is_db_connection_error
from app.graph.router import (
    extract_order_no,
    is_after_sale_progress_query,
    is_complaint_or_urgent,
    is_complaint_policy_query,
    is_explicit_handoff,
    is_greeting,
    is_new_after_sale_request,
    route,
)
from app.graph.state import (
    CHIT_CHAT_LIMIT,
    MAX_CLARIFICATION_ATTEMPTS,
    AgentState,
)
from app.graph.tool_planner import run_order_tool_loop
from app.prompts.answer import (
    KNOWLEDGE_GAP_MARKER,
    build_answer_messages,
    build_answer_pack,
    build_order_tool_answer_messages,
    build_order_tool_answer_pack,
)
from app.prompts.chitchat import build_chitchat_messages, build_chitchat_pack
from app.prompts.tool_planner import build_tool_planner_messages
from app.rag.retriever import (
    DEGRADE_REASON_DB_UNAVAILABLE,
    DEGRADE_REASON_EMBEDDING_FAILED,
    DEGRADE_REASON_VECTOR_FAILED,
    RETRIEVAL_MODE_HYBRID,
    RETRIEVAL_MODE_UNAVAILABLE,
)
from app.schemas.after_sales import AfterSaleFact
from app.schemas.catalog import AmbiguousProduct, ProductFact
from app.schemas.orders import OrderFact
from app.services.tone import (
    deescalation_reply,
    ensure_empathy,
    handoff_reply,
    is_pure_emotion,
)
from app.tools.after_sales import lookup_after_sales
from app.tools.catalog import get_product_price_stock
from app.tools.handoff import build_handoff_payload
from app.tools.knowledge import retrieve_knowledge
from app.tools.local_time import get_local_time
from app.tools.orders import get_order_and_logistics, list_owned_orders
from app.tools.weather import (
    extract_weather_city,
    is_local_time_query,
    is_weather_query,
)

REFUND_REVIEW_THRESHOLD = Decimal("10.00")

GREETING_REPLY = (
    "你好呀！我是智能客服小天，也是您的购物客服助手，可以帮您解答商品咨询、"
    "交易规则，以及查询订单进度。请问有什么可以帮您？"
)

KNOWLEDGE_GAP_REPLY = (
    "抱歉，我还暂时找不到与这个问题相关的内容，不过我已经列入我的学习内容里了。"
    "可以换个说法、补充具体的产品名或文档名称再问一次吗？"
)

KNOWLEDGE_GAP_HANDOFF_REASON = "knowledge_unavailable"
QUERY_SERVICE_UNAVAILABLE_HANDOFF_REASON = "查询服务暂时不可用，已转人工"
KNOWLEDGE_RETRIEVAL_UNAVAILABLE_REPLY = (
    "抱歉，知识检索服务暂时不可用，已为您转人工处理，请稍候。"
)
RETRIEVAL_DEGRADED_HANDOFF_REASON = (
    "检索服务降级，未能完成语义检索（mode={mode}, reason={reason}）"
)
_RETRIEVAL_DEGRADED_REASONS = {
    DEGRADE_REASON_EMBEDDING_FAILED,
    DEGRADE_REASON_VECTOR_FAILED,
}

CHITCHAT_FRIENDLY = (
    "您好，很高兴为您服务！您可以咨询商品信息、退换货规则，"
    "或提供订单号查询物流进度。"
)

CHITCHAT_GUIDANCE = (
    "我们还是聊聊您需要的帮助吧～您可以咨询商品、交易规则，"
    "或提供订单号查询进度。如需人工服务，请回复「转人工」。"
)
CHITCHAT_BUSINESS_GUARD = (
    "这个问题需要按业务问题处理，请补充具体订单号或商品名称，我继续帮您查询。"
)
WEATHER_CITY_REQUIRED = (
    "请告诉我您想查询的城市，我再帮您看天气。"
    "您也可以继续咨询商品、订单或售后问题。"
)
WEATHER_UNAVAILABLE = (
    "抱歉，天气信息暂时查不到，请稍后再试。"
    "您可以继续咨询商品、订单或售后问题。"
)

_RESTRICTED_RETURN_STATUSES = {"待发货", "运输中"}
_MESSAGE_AMOUNT_PATTERN = re.compile(
    r"(?:退款金额|退款|退还|退款申请|金额)"
    r"[^0-9A-Za-z]{0,12}[¥￥]?\s*"
    r"(\d+(?:,\d{3})*(?:\.\d{1,2})?)"
)
_CURRENCY_AMOUNT_PATTERN = re.compile(
    r"[¥￥]\s*(\d+(?:,\d{3})*(?:\.\d{1,2})?)"
)
_PENDING_SLOT_KEYS = ("pending_intent", "pending_slots", "missing_slot")
_MAX_ORDER_LIST_LINES = 10
_SLOT_ANSWER_PREFIX = re.compile(
    r"^(?:就是|是|我要|我想|想查|查询|查一下|查|看看|看一下|请问|帮我查|"
    r"请帮我查)\s*"
)
_SLOT_ANSWER_SUFFIX = re.compile(
    r"\s*(?:的价格|价格|的库存|库存|多少钱|售价|还有货吗|有货吗|可以吗|"
    r"行吗|吗|呢)\s*[。！？!?]*$"
)
_KNOWLEDGE_FOLLOW_UP_PATTERN = re.compile(
    r"^(?:那|那么|这|这个|那个|它|该)|"
    r"(?:刚才|上面|前面|上述)|"
    r"(?:需要|可以|是否|要不要|能不能).*(?:吗|呢|[？?])"
)
_ORDER_LIST_PATTERN = re.compile(
    r"(?:我的|我所有的|我全部的|我?全部的?|全部|所有)\s*订单"
    r"|我(?:都)?(?:有|下过)(?:哪些|什么)订单"
    r"|订单(?:列表|清单)"
)
_ORDER_LIST_EXCLUDE_PATTERN = re.compile(
    r"(?:到哪|物流|快递|状态|发货|什么时候|退款|退货|售后|进度|订单号)"
)
_BUSINESS_GUARD_PATTERN = re.compile(
    r"(订单|物流|快递|发货|退款|退货|换货|售后|价格|多少钱|库存|有货|"
    r"商品|型号|sku|保修|发票|优惠|运费|支付|付款)"
)
_AFTER_SALE_GUARD_PATTERN = re.compile(r"(退款|退货|退换|退掉|售后)")


def _build_handoff(state: AgentState, reason: str) -> dict:
    return build_handoff_payload(state, reason)


def _query_service_unavailable(
    state: AgentState,
    *,
    tool_evidence: dict,
    **extra: object,
) -> dict:
    """Shared outage response for order/after-sale/price tools."""
    return {
        "intent": "handoff",
        "answer": QUERY_SERVICE_UNAVAILABLE_REPLY,
        "handoff": _build_handoff(state, QUERY_SERVICE_UNAVAILABLE_HANDOFF_REASON),
        "tool_evidence": tool_evidence,
        **extra,
    }


@usage_service.with_purpose("answer")
async def _complete_answer(
    state: AgentState,
    messages: list[dict],
    *,
    model: str | None = None,
    max_chars: int | None = None,
    sentinel: str | None = None,
    empathy_text: str | None = None,
) -> str:
    """Complete an answer, forwarding model tokens when a sink is present.

    When ``sentinel`` is set, the whole generation is buffered before anything
    reaches the customer. The knowledge prompt appends its gap marker after the
    generated text, so streaming first and validating later would leak a partial
    answer that is then replaced by the fixed fallback reply.
    """
    chat = state["chat"]
    sink = state.get("stream")
    stream_factory = getattr(chat, "stream", None)
    if sink is not None and callable(stream_factory):
        settings = state.get("settings")
        metrics = state.get("metrics")
        retry_enabled = bool(getattr(settings, "stream_retry_enabled", True))
        partial_fallback_enabled = bool(
            getattr(settings, "stream_partial_fallback_enabled", True)
        )

        policy = getattr(chat, "stream_policy", None)
        if not isinstance(policy, ResiliencePolicy):
            if settings is not None:
                policy = ResiliencePolicy(
                    attempt_timeout_seconds=settings.chat_attempt_timeout_seconds,
                    total_budget_seconds=settings.chat_total_budget_seconds,
                    max_retries=settings.provider_max_retries,
                    backoff_seconds=settings.provider_retry_backoff_seconds,
                )
            else:
                policy = ResiliencePolicy(
                    attempt_timeout_seconds=30.0,
                    total_budget_seconds=60.0,
                    max_retries=2,
                    backoff_seconds=0.5,
                )

        visible_token_emitted = False
        buffered: list[str] = []

        if retry_enabled:
            stream = execute_stream_with_resilience(
                provider="chat",
                stream_factory=lambda: stream_factory(messages, model=model),
                policy=policy,
                metrics=metrics,
                should_stop_retry=lambda: visible_token_emitted,
                on_retry=buffered.clear,
            )
        else:
            stream = stream_factory(messages, model=model)

        try:
            if sentinel is not None:
                async for delta in stream:
                    if delta:
                        buffered.append(delta)
                answer = "".join(buffered).strip()
                if answer and sentinel not in answer:
                    if empathy_text:
                        answer = ensure_empathy(empathy_text, answer)
                    for start in range(0, len(answer), 12):
                        await sink(answer[start : start + 12])
                        visible_token_emitted = True
                        await asyncio.sleep(0.01)
                return answer
            else:
                parts: list[str] = []
                total = 0
                async for delta in stream:
                    if not delta:
                        continue
                    if max_chars is not None:
                        remaining = max_chars - total
                        if remaining <= 0:
                            break
                        delta = delta[:remaining]
                    parts.append(delta)
                    total += len(delta)
                    await sink(delta)
                    visible_token_emitted = True
                answer = "".join(parts).strip()
                if answer:
                    return answer
        except ProviderError:
            if not (retry_enabled and partial_fallback_enabled):
                raise

            # The original stream is never replayed after a visible token. A
            # non-streaming completion produces one coherent answer; the SSE
            # layer replaces the bubble when the text differs from what was
            # already sent.
            try:
                if model:
                    answer = (await chat.complete(messages, model=model)).strip()
                else:
                    answer = (await chat.complete(messages)).strip()
            except ProviderError:
                if metrics:
                    metrics.increment(
                        "provider.stream.fallback_complete.total",
                        provider="chat",
                        outcome="failure",
                    )
                raise

            if metrics:
                metrics.increment(
                    "provider.stream.fallback_complete.total",
                    provider="chat",
                    outcome="success",
                )
            if not answer:
                return answer
            if sentinel is not None and sentinel in answer:
                return answer
            if empathy_text:
                answer = ensure_empathy(empathy_text, answer)
            if not visible_token_emitted:
                for start in range(0, len(answer), 12):
                    await sink(answer[start : start + 12])
                    visible_token_emitted = True
                    await asyncio.sleep(0.01)
            return answer
        finally:
            close = getattr(stream, "aclose", None)
            if callable(close):
                await close()

    if model:
        return (await chat.complete(messages, model=model)).strip()
    return (await chat.complete(messages)).strip()


def _knowledge_unavailable(
    state: AgentState,
    *,
    kb_type: str,
    status: str,
    parent_ids: list[int] | None = None,
    retrieval_mode: str = "",
    degraded_reason: str = "",
    empty: bool = False,
    intent: str = "knowledge_gap",
    answer: str = KNOWLEDGE_GAP_REPLY,
    handoff_reason: str | None = None,
) -> dict:
    knowledge_evidence: dict[str, object] = {
        "kb_type": kb_type,
        "status": status,
    }
    if parent_ids:
        knowledge_evidence["parent_ids"] = parent_ids
    if retrieval_mode or degraded_reason:
        knowledge_evidence["retrieval"] = retrieval_audit(
            retrieval_mode, degraded_reason, empty=empty
        )
    if handoff_reason is None:
        handoff_reason = KNOWLEDGE_GAP_HANDOFF_REASON
        if degraded_reason in _RETRIEVAL_DEGRADED_REASONS:
            handoff_reason = RETRIEVAL_DEGRADED_HANDOFF_REASON.format(
                mode=retrieval_mode, reason=degraded_reason
            )
    tool_evidence = {
        **state.get("tool_evidence", {}),
        "knowledge": knowledge_evidence,
    }
    handoff_state = dict(state)
    handoff_state["sources"] = []
    handoff_state["tool_evidence"] = tool_evidence
    return {
        "intent": intent,
        "answer": answer,
        "sources": [],
        "tool_evidence": tool_evidence,
        "handoff": _build_handoff(handoff_state, handoff_reason),
    }


def _knowledge_retrieval_query(state: AgentState) -> str:
    current = state.get("user_message", "").strip()
    if not current or len(current) > 40:
        return current
    if not _KNOWLEDGE_FOLLOW_UP_PATTERN.search(current):
        return current

    history = state.get("history", [])
    for message in reversed(history):
        if message.get("role") != "user":
            continue
        previous = str(message.get("content") or "").strip()
        if previous and previous != current:
            return f"{previous}\n{current}"
        break
    return current


def _clear_pending(slots: dict) -> dict:
    cleaned = dict(slots)
    for key in _PENDING_SLOT_KEYS:
        cleaned.pop(key, None)
    cleaned.pop("last_question", None)
    return cleaned


def _clarify(
    state: AgentState,
    question: str,
    *,
    pending_intent: str | None = None,
    pending_slots: dict | None = None,
    missing_slot: str | None = None,
) -> dict:
    attempts = state.get("clarification_attempts", 0) + 1
    slots = _clear_pending(state.get("slots", {}))
    if pending_intent and missing_slot:
        slots.update(
            {
                "pending_intent": pending_intent,
                "pending_slots": pending_slots or {},
                "missing_slot": missing_slot,
                "last_question": question,
            }
        )
    if attempts >= MAX_CLARIFICATION_ATTEMPTS:
        return {
            "intent": "handoff",
            "answer": "抱歉，多次未能确认您的需求，已为您转接人工客服，请稍候。",
            "handoff": _build_handoff(state, "多次澄清失败"),
            "clarification_attempts": attempts,
            "slots": _clear_pending(slots),
        }
    return {
        "intent": "clarification",
        "clarify_question": question,
        "clarification_attempts": attempts,
        "answer": question,
        "slots": slots,
    }


def _pending_continuation(state: AgentState) -> dict | None:
    slots = state.get("slots", {})
    pending_intent = str(slots.get("pending_intent") or "").strip()
    missing_slot = str(slots.get("missing_slot") or "").strip()
    pending_slots = slots.get("pending_slots")
    if not pending_intent or not missing_slot or not isinstance(pending_slots, dict):
        return None

    user_message = state.get("user_message", "").strip()
    resumed = _clear_pending({**slots, **pending_slots})
    if missing_slot == "order_no":
        order_no = extract_order_no(user_message)
        if not order_no:
            return None
        resumed["order_no"] = order_no
        return {"intent": pending_intent, "slots": resumed}

    if missing_slot == "product":
        product = _slot_answer_text(user_message)
        if not product:
            return None
        resumed["product"] = product
        return {"intent": pending_intent, "slots": resumed}
    return None


def _slot_answer_text(message: str) -> str:
    if is_greeting(message) or is_explicit_handoff(message):
        return ""
    cleaned = _SLOT_ANSWER_PREFIX.sub("", message.strip())
    cleaned = _SLOT_ANSWER_SUFFIX.sub("", cleaned)
    cleaned = cleaned.strip(" \t\r\n，,。！？!?~～")
    if not cleaned or len(cleaned) > 200:
        return ""
    return cleaned


def _is_order_list_query(message: str) -> bool:
    # A concrete order number or a status/logistics question keeps the turn
    # scoped to one order; "我的订单" alone is the order-list entry point.
    if extract_order_no(message):
        return False
    if _ORDER_LIST_EXCLUDE_PATTERN.search(message):
        return False
    return bool(_ORDER_LIST_PATTERN.search(message))


def _parse_money(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    cleaned = str(value).strip().replace(",", "").replace("元", "").replace("¥", "")
    cleaned = cleaned.replace("￥", "").strip()
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", cleaned):
        return None
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return amount


def _message_refund_amount(message: str) -> Decimal | None:
    match = _MESSAGE_AMOUNT_PATTERN.search(message) or _CURRENCY_AMOUNT_PATTERN.search(
        message
    )
    return _parse_money(match.group(1)) if match else None


def _money_text(amount: Decimal) -> str:
    return f"{amount:.2f}"


def _format_order_items(fact: OrderFact) -> str:
    """Render order items without leaking JSON or losing the product answer."""
    parts: list[str] = []
    for item in fact.items:
        label = item.product_name or "商品信息未记录"
        details = "/".join(
            value for value in (item.model, item.color) if value
        )
        if details:
            label = f"{label}（{details}）"
        if item.quantity > 1:
            label = f"{label} x{item.quantity}"
        parts.append(label)
    return "、".join(parts)


async def route_node(state: AgentState) -> dict:
    user_message = state.get("user_message", "").strip()
    existing_slots = state.get("slots", {})
    if is_greeting(user_message):
        return {"intent": "greeting", "slots": _clear_pending(existing_slots)}
    # "投诉规则/怎么投诉" is a policy question; only an actual complaint or
    # urgent escalation goes straight to handoff. This guard prevents the
    # router from confusing the two common phrasings.
    if not is_complaint_policy_query(user_message) and (
        is_explicit_handoff(user_message) or is_complaint_or_urgent(user_message)
    ):
        return {"intent": "handoff", "slots": _clear_pending(existing_slots)}
    # Pure hostility or emotional venting must never enter ticket-limit logic.
    # A mixed message ("气死了，退款怎么还没到") still goes to its business
    # node, where the answer prompt applies empathy before the factual reply.
    if is_pure_emotion(user_message):
        return {
            "intent": "deescalation",
            "slots": _clear_pending(existing_slots),
        }
    pending = _pending_continuation(state)
    if pending is not None:
        return pending
    if is_after_sale_progress_query(user_message) or is_new_after_sale_request(
        user_message
    ):
        slots = _clear_pending(existing_slots)
        slots.update({
            "after_sale_action": (
                "progress"
                if is_after_sale_progress_query(user_message)
                else "new_request"
            )
        })
        order_no = extract_order_no(user_message)
        if order_no:
            slots["order_no"] = order_no
        return {"intent": "after_sale", "slots": slots}

    chat = state["chat"]
    router_agent = getattr(state.get("agents"), "router", None)
    decision = await route(
        chat,
        state.get("history", []),
        user_message,
        slots=existing_slots,
        model=getattr(router_agent, "model", None),
        system_prompt=getattr(router_agent, "system_prompt", None),
        settings=state.get("settings"),
    )
    if decision is None:
        order_no = extract_order_no(user_message)
        if order_no and not _AFTER_SALE_GUARD_PATTERN.search(user_message):
            slots = _clear_pending(existing_slots)
            slots["order_no"] = order_no
            slots.pop("query_scope", None)
            return {"intent": "order", "slots": slots}
        return {
            "intent": "clarification",
            "clarify_question": "抱歉，我没太理解您的意思，请您再描述一下要咨询的商品或订单问题。",
        }
    slots = _clear_pending(existing_slots)
    for key, value in decision.slots.items():
        if isinstance(value, str):
            value = value.strip()
            if not value:
                # The optimized router prompt always emits all five slots with
                # "" for missing values. Empty strings must not erase context
                # carried over from earlier turns.
                if key == "query_scope" and decision.intent == "order":
                    slots.pop("query_scope", None)
                continue
        slots[key] = value
    if decision.intent == "order":
        if _is_order_list_query(user_message):
            slots.pop("order_no", None)
            slots["query_scope"] = "list"
        elif slots.get("order_no"):
            slots.pop("query_scope", None)
    return {
        "intent": decision.intent,
        "slots": slots,
    }


async def greeting_node(state: AgentState) -> dict:
    return {"answer": GREETING_REPLY}


async def knowledge_node(state: AgentState) -> dict:
    kb_type = "product" if state.get("intent") == "product_knowledge" else "policy"
    providers = state["providers"]
    session = state["session"]
    try:
        result = await retrieve_knowledge(
            session, _knowledge_retrieval_query(state), kb_type, providers
        )
    except Exception:
        return _knowledge_unavailable(
            state,
            kb_type=kb_type,
            status="retrieval_failed",
        )
    if result.is_empty:
        retrieval_mode = getattr(result, "retrieval_mode", "")
        degraded_reason = getattr(result, "degraded_reason", "")
        if (
            retrieval_mode == RETRIEVAL_MODE_UNAVAILABLE
            and degraded_reason == DEGRADE_REASON_DB_UNAVAILABLE
        ):
            return _knowledge_unavailable(
                state,
                kb_type=kb_type,
                status="retrieval_unavailable",
                retrieval_mode=retrieval_mode,
                degraded_reason=degraded_reason,
                empty=True,
                intent="handoff",
                answer=KNOWLEDGE_RETRIEVAL_UNAVAILABLE_REPLY,
                handoff_reason=KNOWLEDGE_RETRIEVAL_UNAVAILABLE_REASON,
            )
        return _knowledge_unavailable(
            state,
            kb_type=kb_type,
            status="not_found",
            retrieval_mode=retrieval_mode,
            degraded_reason=degraded_reason,
            empty=True,
        )

    retrieval_mode = getattr(result, "retrieval_mode", RETRIEVAL_MODE_HYBRID)
    degraded_reason = getattr(result, "degraded_reason", "")

    knowledge_agent = getattr(state.get("agents"), "knowledge", None)
    history = state.get("history", [])
    current = state.get("user_message", "").strip()
    if not _KNOWLEDGE_FOLLOW_UP_PATTERN.search(current):
        history = []
    settings = state.get("settings")
    context_manifest = None
    if context_engine_enabled(settings):
        pack = build_answer_pack(
            history,
            current,
            result.context,
            slots=state.get("slots", {}),
            system_prompt=getattr(knowledge_agent, "system_prompt", None),
            settings=settings,
        )
        messages = pack.to_messages()
        context_manifest = pack.manifest.as_dict()
    else:
        messages = build_answer_messages(
            history,
            current,
            result.context,
            "",
            system_prompt=getattr(knowledge_agent, "system_prompt", None),
        )
    model = getattr(knowledge_agent, "model", None)
    context_manifest = attach_retrieval_audit(
        context_manifest,
        retrieval_mode=retrieval_mode,
        degraded_reason=degraded_reason,
    )
    answer = await _complete_answer(
        state,
        messages,
        model=model,
        sentinel=KNOWLEDGE_GAP_MARKER,
        empathy_text=current,
    )
    answer = answer.strip()
    if KNOWLEDGE_GAP_MARKER in answer or (
        "人工客服" in answer
        and ("暂时无法确认" in answer or "没有相关" in answer)
    ):
        return _knowledge_unavailable(
            state,
            kb_type=kb_type,
            status="insufficient_context",
            parent_ids=result.parent_ids,
        )
    if not answer:
        return _knowledge_unavailable(
            state,
            kb_type=kb_type,
            status="empty_answer",
        )
    return {
        "answer": answer,
        "sources": [s.__dict__ for s in result.sources],
        "grounding_context": result.context,
        "tool_evidence": {
            "kb_type": kb_type,
            "parent_ids": result.parent_ids,
            "retrieval": retrieval_audit(retrieval_mode, degraded_reason),
        },
        "context_manifest": context_manifest,
    }


async def catalog_node(state: AgentState) -> dict:
    session = state["session"]
    slots = state.get("slots", {})
    product = (slots.get("product") or slots.get("sku") or "").strip()
    if not product:
        return _clarify(
            state,
            "请问您想查询哪件商品的价格或库存呢？",
            pending_intent="price_stock",
            missing_slot="product",
        )
    try:
        fact = await get_product_price_stock(session, product)
    except Exception as exc:
        if is_db_connection_error(exc):
            return _query_service_unavailable(
                state,
                tool_evidence={
                    "product": {
                        "status": "unavailable",
                        "reason": "db_unavailable",
                    }
                },
            )
        return {
            "intent": "handoff",
            "answer": KNOWLEDGE_GAP_REPLY,
            "handoff": _build_handoff(state, "工具查询失败"),
        }

    if isinstance(fact, ProductFact):
        evidence = fact.model_dump(mode="json")
        answer = (
            f"商品「{fact.name}」（SKU：{fact.sku}）当前售价为 ¥{fact.price} 元，"
            f"库存 {fact.stock} 件。价格与库存实时更新，以下单页面为准。"
        )
        return {"answer": answer, "tool_evidence": {"product": evidence}}
    if isinstance(fact, AmbiguousProduct):
        names = "、".join(f"「{c.name}」" for c in fact.candidates)
        return _clarify(
            state,
            f"您想查询的是哪一件呢？{names}。请告诉我具体名称或 SKU。",
            pending_intent="price_stock",
            missing_slot="product",
        )
    return {
        "answer": f"抱歉，没有找到与「{product}」匹配的商品，请确认名称或 SKU 后重试。",
    }


async def order_node(state: AgentState) -> dict:
    session = state["session"]
    slots = state.get("slots", {})
    order_no = (slots.get("order_no") or "").strip()
    query_scope = (slots.get("query_scope") or "").strip()
    if not order_no and query_scope != "list":
        return _clarify(
            state,
            "请问您的订单号是多少？提供订单号后我可以帮您查询订单状态和物流进度。",
            pending_intent="order",
            missing_slot="order_no",
        )

    user_id = state.get("user_id")
    if query_scope == "list":
        try:
            facts = await list_owned_orders(session, user_id)
        except Exception as exc:
            if is_db_connection_error(exc):
                return _query_service_unavailable(
                    state,
                    tool_evidence={
                        "orders": {
                            "status": "unavailable",
                            "reason": "db_unavailable",
                        }
                    },
                )
            return {
                "intent": "handoff",
                "answer": KNOWLEDGE_GAP_REPLY,
                "handoff": _build_handoff(state, "工具查询失败"),
            }
        if not facts:
            return {
                "answer": "当前账号暂未查询到订单记录。",
                "tool_evidence": {"orders": []},
            }

        lines = [f"当前账号共有 {len(facts)} 笔订单："]
        for index, fact in enumerate(
            facts[:_MAX_ORDER_LIST_LINES], start=1
        ):
            product_names = "、".join(
                item.product_name for item in fact.items
            ) or "商品信息未记录"
            lines.append(
                f"{index}. {fact.order_no}，状态「{fact.status}」，"
                f"金额 ¥{_money_text(fact.total_amount)} 元，"
                f"下单时间 {fact.created_at:%Y-%m-%d %H:%M}，"
                f"商品：{product_names}"
            )
        if len(facts) > _MAX_ORDER_LIST_LINES:
            lines.append(
                f"仅展示最近 {_MAX_ORDER_LIST_LINES} 笔，"
                f"共 {len(facts)} 笔订单。"
            )
        return {
            "answer": "\n".join(lines),
            "tool_evidence": {
                "orders": [fact.model_dump(mode="json") for fact in facts]
            },
        }

    try:
        fact = await get_order_and_logistics(session, user_id, order_no)
    except Exception as exc:
        if is_db_connection_error(exc):
            return _query_service_unavailable(
                state,
                tool_evidence={
                    "order": {
                        "status": "unavailable",
                        "reason": "db_unavailable",
                    }
                },
            )
        return {
            "intent": "handoff",
            "answer": KNOWLEDGE_GAP_REPLY,
            "handoff": _build_handoff(state, "工具查询失败"),
        }

    if isinstance(fact, OrderFact):
        evidence = fact.model_dump(mode="json")
        lines = [
            f"您的订单 {fact.order_no} 当前状态为「{fact.status}」，"
            f"订单金额 ¥{fact.total_amount} 元。"
        ]
        items = _format_order_items(fact)
        if items:
            lines.append(f"商品：{items}")
        if fact.logistics:
            latest = fact.logistics[-1]
            lines.append(f"最新物流：{latest.status}（{latest.location}）{latest.description}".rstrip())
        answer = "\n".join(lines)
        return {"answer": answer, "tool_evidence": {"order": evidence}}
    # Missing and unauthorized orders return the same non-enumerating message.
    return {
        "answer": "抱歉，未查询到该订单，请核对订单号后重试。",
    }


async def order_fc_node(state: AgentState) -> dict:
    """Read-only Function Calling pilot with deterministic fallback.

    The planner may only choose an allowlisted order tool and fill ``order_no``.
    ``user_id`` never comes from model output. Any planning error, non-ok tool
    result, empty list, or empty answer falls back to the existing order node.
    """
    settings = state.get("settings")
    if not settings or not getattr(settings, "fc_readonly_enabled", False):
        return await order_node(state)

    planner_messages = build_tool_planner_messages(
        state.get("history", []),
        state.get("user_message", ""),
        slots=state.get("slots", {}),
        settings=settings,
    )
    try:
        plan = await run_order_tool_loop(
            chat=state["chat"],
            settings=settings,
            messages=planner_messages,
            session=state["session"],
            user_id=state["user_id"],
            metrics=state.get("metrics"),
        )
    except Exception:
        result = await order_node(state)
        result["fc"] = {
            "enabled": True,
            "steps": 0,
            "fallback_reason": "planner_error",
            "tool_calls": [],
        }
        return result

    empty_list = plan.evidence.get("orders") == []
    if plan.fallback_reason or not plan.evidence or empty_list:
        result = await order_node(state)
        result["fc"] = plan.trace()
        return result

    context_manifest = None
    if context_engine_enabled(settings):
        pack = build_order_tool_answer_pack(
            state.get("history", []),
            state.get("user_message", ""),
            plan.evidence,
            slots=state.get("slots", {}),
            settings=settings,
        )
        answer_messages = pack.to_messages()
        context_manifest = pack.manifest.as_dict()
    else:
        evidence_text = json.dumps(
            plan.evidence, ensure_ascii=False, default=str
        )
        answer_messages = build_order_tool_answer_messages(
            state.get("history", []),
            state.get("user_message", ""),
            evidence_text,
        )
    knowledge_agent = getattr(state.get("agents"), "knowledge", None)
    answer_model = getattr(knowledge_agent, "model", None)
    try:
        answer = await _complete_answer(
            state,
            answer_messages,
            model=answer_model,
        )
    except ProviderError:
        result = await order_node(state)
        result["fc"] = plan.trace()
        return result

    answer = (answer or "").strip()
    if not answer or KNOWLEDGE_GAP_MARKER in answer:
        result = await order_node(state)
        result["fc"] = plan.trace()
        return result

    return {
        "intent": "order",
        "answer": answer,
        "tool_evidence": plan.evidence,
        "fc": plan.trace(),
        "context_manifest": context_manifest,
    }


def _order_evidence(fact: OrderFact) -> dict:
    return {
        "order_no": fact.order_no,
        "status": fact.status,
        "total_amount": _money_text(fact.total_amount),
    }


def _after_sale_record(fact: AfterSaleFact) -> dict:
    evidence = fact.model_dump(mode="json", exclude={"updated_at"})
    evidence["refund_amount"] = (
        _money_text(fact.refund_amount) if fact.refund_amount is not None else None
    )
    return evidence


def _after_sale_context(
    *,
    status: str,
    order_no: str,
    order_status: str | None,
    service_type: str,
    records: list[dict] | None = None,
    handoff_required: bool = False,
) -> dict:
    return {
        "status": status,
        "order_no": order_no,
        "order_status": order_status,
        "service_type": service_type,
        "records": records or [],
        "handoff_required": handoff_required,
    }


def _after_sale_type(state: AgentState) -> str:
    slots = state.get("slots", {})
    explicit = str(slots.get("service_type") or slots.get("after_sale_type") or "")
    if explicit:
        return explicit
    message = state.get("user_message", "")
    if "换货" in message:
        return "换货"
    if "退货退款" in message or ("退货" in message and "退款" in message):
        return "退货退款"
    if "退款" in message:
        return "退款"
    if "退货" in message or "退掉" in message:
        return "退货"
    return "售后"


def _format_after_sale_fact(fact: AfterSaleFact, index: int) -> str:
    amount = (
        f"¥{_money_text(fact.refund_amount)} 元"
        if fact.refund_amount is not None
        else "未填写"
    )
    return (
        f"{index}. 类型：{fact.service_type}；状态：{fact.status}；"
        f"退款金额：{amount}；原因：{fact.reason or '未填写'}；"
        f"申请时间：{fact.created_at:%Y-%m-%d %H:%M}。"
    )


async def after_sale_node(state: AgentState) -> dict:
    session = state["session"]
    slots = state.get("slots", {})
    action = str(slots.get("after_sale_action") or "").strip()
    if action not in {"progress", "new_request"}:
        action = (
            "progress"
            if is_after_sale_progress_query(state.get("user_message", ""))
            else "new_request"
        )
    service_type = _after_sale_type(state)
    order_no = (slots.get("order_no") or "").strip()
    if not order_no:
        return _clarify(
            state,
            "请问您的订单号是多少？提供订单号后我可以帮您查询售后记录或说明申请方式。",
            pending_intent="after_sale",
            pending_slots={
                "after_sale_action": action,
                "service_type": service_type,
            },
            missing_slot="order_no",
        )

    user_id = state.get("user_id")
    evidence: dict = {}
    try:
        order = await get_order_and_logistics(session, user_id, order_no)
    except Exception as exc:
        after_sale_context = _after_sale_context(
            status="query_error",
            order_no=order_no,
            order_status=None,
            service_type=service_type,
            handoff_required=False,
        )
        if is_db_connection_error(exc):
            return _query_service_unavailable(
                state,
                tool_evidence={
                    "order": {
                        "status": "unavailable",
                        "reason": "db_unavailable",
                    }
                },
                after_sale_context=after_sale_context,
            )
        return {
            "intent": "handoff",
            "answer": KNOWLEDGE_GAP_REPLY,
            "handoff": _build_handoff(state, "工具查询失败"),
            "tool_evidence": evidence,
            "after_sale_context": after_sale_context,
        }

    if not isinstance(order, OrderFact):
        return {
            "answer": "抱歉，未查询到该订单，请核对订单号后重试。",
            "after_sale_context": _after_sale_context(
                status="not_available",
                order_no=order_no,
                order_status=None,
                service_type=service_type,
            ),
        }

    evidence["order"] = _order_evidence(order)
    evidence["threshold"] = {
        "applied": False,
        "amount": None,
        "limit": _money_text(REFUND_REVIEW_THRESHOLD),
        "exceeded": False,
    }

    if action == "progress":
        try:
            facts = await lookup_after_sales(session, user_id, order_no)
        except Exception as exc:
            after_sale_context = _after_sale_context(
                status="query_error",
                order_no=order_no,
                order_status=order.status,
                service_type=service_type,
                handoff_required=False,
            )
            if is_db_connection_error(exc):
                return _query_service_unavailable(
                    state,
                    tool_evidence={
                        **evidence,
                        "after_sale": {
                            "status": "unavailable",
                            "reason": "db_unavailable",
                        },
                    },
                    after_sale_context=after_sale_context,
                )
            return {
                "intent": "handoff",
                "answer": KNOWLEDGE_GAP_REPLY,
                "handoff": _build_handoff(state, "工具查询失败"),
                "tool_evidence": evidence,
                "after_sale_context": after_sale_context,
            }
        if facts is None:
            return {
                "answer": "抱歉，未查询到该订单，请核对订单号后重试。",
                "after_sale_context": _after_sale_context(
                    status="not_available",
                    order_no=order_no,
                    order_status=None,
                    service_type=service_type,
                ),
            }

        evidence["after_sale"] = [fact.model_dump(mode="json") for fact in facts]
        records = [_after_sale_record(fact) for fact in facts]
        after_sale_context = _after_sale_context(
            status="has_records" if facts else "no_records",
            order_no=order_no,
            order_status=order.status,
            service_type=service_type,
            records=records,
        )
        if not facts:
            return {
                "answer": (
                    f"订单 {order.order_no} 当前状态为「{order.status}」。"
                    "暂未查询到售后记录，您可以在订单详情页核对售后入口；"
                    "如仍未找到，可回复「转人工」进一步核实。"
                ),
                "tool_evidence": evidence,
                "after_sale_context": after_sale_context,
            }

        lines = [
            f"订单 {order.order_no} 当前状态为「{order.status}」，"
            f"查询到 {len(facts)} 条售后记录："
        ]
        lines.extend(
            _format_after_sale_fact(fact, index)
            for index, fact in enumerate(facts, start=1)
        )
        lines.append("以上为当前系统记录，具体处理结果以售后页面为准。")
        return {
            "answer": "\n".join(lines),
            "tool_evidence": evidence,
            "after_sale_context": after_sale_context,
        }

    if order.status in _RESTRICTED_RETURN_STATUSES:
        evidence["after_sale"] = []
        return {
            "answer": (
                f"订单 {order.order_no} 当前状态为「{order.status}」。"
                "当前无法直接办理退货退款，建议您先在订单详情页查看是否可申请拦截、"
                "拒收或联系人工客服核实后续处理方式。"
            ),
            "tool_evidence": evidence,
            "after_sale_context": _after_sale_context(
                status="no_records",
                order_no=order_no,
                order_status=order.status,
                service_type=service_type,
            ),
        }

    is_refund_request = "退款" in service_type
    if not is_refund_request:
        evidence["after_sale"] = []
        return {
            "answer": (
                f"您咨询的是订单 {order.order_no} 的{service_type}。"
                "您可以在订单详情页查看售后入口并提交申请，平台会按订单和售后规则审核。"
                "当前仅提供操作指引，未实际办理售后。"
            ),
            "tool_evidence": evidence,
            "after_sale_context": _after_sale_context(
                status="no_records",
                order_no=order_no,
                order_status=order.status,
                service_type=service_type,
            ),
        }

    requested_amount = (
        _parse_money(slots.get("refund_amount"))
        or _message_refund_amount(state.get("user_message", ""))
        or order.total_amount
    )
    small_refund = requested_amount < REFUND_REVIEW_THRESHOLD
    exceeded = requested_amount >= REFUND_REVIEW_THRESHOLD
    evidence["threshold"] = {
        "applied": True,
        "amount": _money_text(requested_amount),
        "limit": _money_text(REFUND_REVIEW_THRESHOLD),
        "exceeded": exceeded,
        "auto_small_refund": small_refund,
    }
    evidence["after_sale"] = []

    if small_refund:
        handoff_state = dict(state)
        handoff_state["tool_evidence"] = evidence
        handoff = _build_handoff(handoff_state, "small_refund_auto_resolved")
        handoff["category"] = "refund"
        handoff["auto_resolve"] = True
        return {
            "intent": "after_sale",
            "answer": (
                f"您的退款申请金额 ¥{_money_text(requested_amount)} 元，"
                "已按小额退款流程受理并标记为已解决；"
                "退款到账请以支付渠道通知为准。"
            ),
            "handoff": handoff,
            "tool_evidence": evidence,
            "after_sale_context": _after_sale_context(
                status="no_records",
                order_no=order_no,
                order_status=order.status,
                service_type=service_type,
            ),
        }

    if exceeded:
        reason = (
            f"新退款金额 {_money_text(requested_amount)} 元"
            f"达到 {_money_text(REFUND_REVIEW_THRESHOLD)} 元人工审核线"
        )
        handoff_state = dict(state)
        handoff_state["tool_evidence"] = evidence
        handoff = _build_handoff(handoff_state, reason)
        handoff["category"] = "refund"
        return {
            "intent": "handoff",
            "answer": (
                f"您的退款金额 ¥{_money_text(requested_amount)} 元达到 "
                f"{_money_text(REFUND_REVIEW_THRESHOLD)} 元人工审核线，"
                "需要人工客服进一步核实，已为您转接人工客服。"
            ),
            "handoff": handoff,
            "tool_evidence": evidence,
            "after_sale_context": _after_sale_context(
                status="no_records",
                order_no=order_no,
                order_status=order.status,
                service_type=service_type,
                handoff_required=True,
            ),
        }

    return {
        "answer": (
            f"您咨询的是订单 {order.order_no} 的退款。"
            "您可以在订单详情页查看退款入口并提交申请，平台会按订单和售后规则审核。"
            "当前仅提供操作指引，未实际办理退款。"
        ),
        "tool_evidence": evidence,
        "after_sale_context": _after_sale_context(
            status="no_records",
            order_no=order_no,
            order_status=order.status,
            service_type=service_type,
        ),
    }


def _truncate_at_sentence(text: str, max_chars: int) -> str:
    """Trim to the last sentence boundary before ``max_chars``."""
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    window = cleaned[:max_chars]
    best = -1
    for marker in ("。", "！", "？", "!", "?", "；", ";", "\n"):
        index = window.rfind(marker)
        if index > best:
            best = index
    if best >= max_chars // 2:
        return window[: best + 1].rstrip()
    return window.rstrip()


async def deescalation_node(state: AgentState) -> dict:
    """Answer pure emotion safely, without creating a needless ticket."""
    return {
        "intent": "deescalation",
        "answer": deescalation_reply(state.get("user_message", "")),
    }


async def chitchat_node(state: AgentState) -> dict:
    streak = state.get("chit_chat_streak", 0)
    if streak >= CHIT_CHAT_LIMIT:
        return {"answer": CHITCHAT_GUIDANCE, "chit_chat_streak": streak}

    user_message = state.get("user_message", "").strip()
    if _BUSINESS_GUARD_PATTERN.search(user_message):
        # The router should have sent this to a business node. If it did not,
        # do not let the chitchat model invent an answer for a business query.
        return {"answer": CHITCHAT_BUSINESS_GUARD, "chit_chat_streak": streak}

    chitchat_agent = getattr(state.get("agents"), "chitchat", None)
    # Legacy unit tests invoke this node without the runtime agent registry.
    if chitchat_agent is None:
        return {
            "answer": CHITCHAT_FRIENDLY,
            "chit_chat_streak": streak + 1,
        }

    facts: dict = {}
    tool_evidence: dict = {}

    if is_weather_query(user_message):
        city = extract_weather_city(user_message)
        if not city:
            return {
                "answer": WEATHER_CITY_REQUIRED,
                "chit_chat_streak": streak + 1,
                "tool_evidence": {"weather": {"status": "missing_city"}},
            }

        weather = state.get("weather")
        if weather is None:
            return {
                "answer": WEATHER_UNAVAILABLE,
                "chit_chat_streak": streak + 1,
                "tool_evidence": {
                    "weather": {"status": "unavailable", "city": city}
                },
            }
        try:
            weather_text = await weather.query(city)
        except Exception:
            return {
                "answer": WEATHER_UNAVAILABLE,
                "chit_chat_streak": streak + 1,
                "tool_evidence": {
                    "weather": {"status": "unavailable", "city": city}
                },
            }
        weather_fact = {
            "status": "success",
            "city": city,
            "data": weather_text,
        }
        facts["weather"] = weather_fact
        tool_evidence["weather"] = weather_fact
    elif is_local_time_query(user_message):
        local_time = state.get("local_time")
        local_time_fact = (
            local_time() if callable(local_time) else get_local_time()
        )
        return {
            "answer": (
                f"现在是{local_time_fact['text']}。"
                "还有什么商品、订单或售后问题需要我帮您处理吗？"
            ),
            "chit_chat_streak": streak + 1,
            "tool_evidence": {"local_time": local_time_fact},
        }

    settings = state.get("settings")
    context_manifest = None
    if context_engine_enabled(settings):
        pack = build_chitchat_pack(
            state.get("history", []),
            user_message,
            facts,
            settings=settings,
        )
        messages = pack.to_messages()
        context_manifest = pack.manifest.as_dict()
    else:
        messages = build_chitchat_messages(
            state.get("history", []),
            user_message,
            facts,
        )
    model = getattr(chitchat_agent, "model", None)
    answer = await _complete_answer(state, messages, model=model, max_chars=200)
    answer = _truncate_at_sentence(answer, 200)
    if not answer:
        answer = "您好，我在呢。请问今天有什么可以帮您？"

    result = {
        "answer": answer,
        "chit_chat_streak": streak + 1,
        "context_manifest": context_manifest,
    }
    if tool_evidence:
        result["tool_evidence"] = tool_evidence
    return result


async def clarification_node(state: AgentState) -> dict:
    question = state.get("clarify_question") or "请您再描述一下需要帮助的内容。"
    return _clarify(state, question)


async def handoff_node(state: AgentState) -> dict:
    return {
        "intent": "handoff",
        "answer": handoff_reply(state.get("user_message", "")),
        "handoff": _build_handoff(state, "用户请求人工服务"),
    }
