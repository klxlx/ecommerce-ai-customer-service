"""Shared state values used across storage, APIs, logs, and provider code."""

from __future__ import annotations

from enum import StrEnum


class ConversationStatus(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class Intent(StrEnum):
    GREETING = "greeting"
    PRODUCT_KNOWLEDGE = "product_knowledge"
    POLICY_KNOWLEDGE = "policy_knowledge"
    PRICE_STOCK = "price_stock"
    ORDER = "order"
    AFTER_SALE = "after_sale"
    CHIT_CHAT = "chit_chat"
    CLARIFICATION = "clarification"
    HANDOFF = "handoff"


class MessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


class ToolName(StrEnum):
    ORDER = "order"
    AFTER_SALE = "after_sale"
    CATALOG = "catalog"
    KNOWLEDGE = "knowledge"
    NONE = "none"


class AfterSaleContextStatus(StrEnum):
    HAS_RECORDS = "has_records"
    NO_RECORDS = "no_records"
    NOT_AVAILABLE = "not_available"
    QUERY_ERROR = "query_error"


class HandoffStatus(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"


# Handoff reason used when the knowledge store itself is unreachable.
KNOWLEDGE_RETRIEVAL_UNAVAILABLE_REASON = "知识检索服务不可用，已转人工"

# Shared customer-facing reply for order/after-sale/price tool outages.
QUERY_SERVICE_UNAVAILABLE_REPLY = "查询服务暂时不可用，已为您转人工处理，请稍候。"


class ProviderStatus(StrEnum):
    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"

