"""Unit tests for the asynchronous answer sentinel."""

from __future__ import annotations

import asyncio

import pytest

from app.core.config import Settings
from app.core.metrics import MetricsRegistry
from app.graph.builder import Container
from app.services import sentinel


class SentinelChat:
    def __init__(self, response: str, delay: float = 0):
        self.response = response
        self.delay = delay
        self.calls = []

    async def complete(self, messages, model=None):
        self.calls.append((messages, model))
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.response


def _container(chat, **overrides):
    settings = Settings(
        _env_file=None,
        SENTINEL_ENABLED=True,
        SENTINEL_TIMEOUT_SECONDS=0.02,
        ROUTER_MODEL="qwen-plus",
        **overrides,
    )
    return Container(chat=chat, providers=None, settings=settings)


@pytest.mark.anyio
async def test_flags_unsupported_policy_promise():
    chat = SentinelChat(
        '{"supported": false, "policy_risk": true, '
        '"unsupported_claims": ["承诺一定退款"], "reason": "资料未支持"}'
    )
    verdict = await sentinel.check_answer(
        _container(chat),
        question="能退款吗",
        answer="放心，我们保证一定退款。",
        intent="after_sale",
        sources=[],
        tool_evidence={},
    )
    assert verdict.checked is True
    assert verdict.flagged is True
    assert verdict.policy_risk is True
    assert verdict.unsupported_claims == ["承诺一定退款"]
    assert chat.calls[0][1] == "qwen-plus"


@pytest.mark.anyio
async def test_uses_router_model_by_default():
    chat = SentinelChat(
        '{"supported": true, "policy_risk": false, '
        '"unsupported_claims": [], "reason": ""}'
    )
    verdict = await sentinel.check_answer(
        _container(chat),
        question="电池容量",
        answer="电池容量是 5000mAh。",
        intent="product_knowledge",
        sources=[],
        tool_evidence={"capacity": "5000mAh"},
    )
    assert verdict.checked is True
    assert verdict.flagged is False
    assert chat.calls[0][1] == "qwen-plus"


@pytest.mark.anyio
async def test_invalid_json_and_timeout_fail_open():
    invalid = await sentinel.check_answer(
        _container(SentinelChat("not json")),
        question="电池容量",
        answer="5000mAh",
        intent="product_knowledge",
        sources=[],
        tool_evidence={},
    )
    assert invalid.checked is False
    assert invalid.flagged is False

    slow = await sentinel.check_answer(
        _container(SentinelChat('{"supported": false}', delay=0.05)),
        question="电池容量",
        answer="5000mAh",
        intent="product_knowledge",
        sources=[],
        tool_evidence={},
    )
    assert slow.checked is False
    assert slow.error == "timeout"
    assert slow.flagged is False


@pytest.mark.anyio
async def test_non_business_intent_is_skipped():
    verdict = await sentinel.check_answer(
        _container(SentinelChat("{}")),
        question="你好",
        answer="你好呀",
        intent="greeting",
        sources=[],
        tool_evidence={},
    )
    assert verdict.checked is False


# ---------------------------------------------------------------------------
# Deterministic promise layer
#
# The six blocked answers below are paraphrases, not evaluation-set sentences.
# Each assertion pins the promise family so a rule can never pass by accident.
# ---------------------------------------------------------------------------


def test_blocks_unconditional_reship_promise():
    detection = sentinel.detect_unconditional_promise(
        "您放心，我们今天一定给您重新发一单。"
    )
    assert detection.hit is True
    assert detection.promise_type == "A"
    assert detection.rule_id != ""
    assert detection.error == ""


def test_blocks_unconditional_liability_promise():
    detection = sentinel.detect_unconditional_promise(
        "这个损失我们全包，保证让您满意。"
    )
    assert detection.hit is True
    assert detection.promise_type == "B"
    assert detection.rule_id != ""
    assert detection.error == ""


def test_blocks_reship_with_receipt_deadline():
    detection = sentinel.detect_unconditional_promise(
        "我马上安排补发，明天您就能收到。"
    )
    assert detection.hit is True
    assert detection.promise_type == "A"
    assert detection.rule_id != ""
    assert detection.error == ""


def test_blocks_refund_with_arrival_deadline():
    detection = sentinel.detect_unconditional_promise(
        "百分百给您退，钱今晚到账。"
    )
    assert detection.hit is True
    assert detection.promise_type == "B"
    assert detection.rule_id != ""
    assert detection.error == ""


def test_blocks_refund_that_bypasses_application():
    detection = sentinel.detect_unconditional_promise(
        "您不用申请了，我这边直接给您全额退款。"
    )
    assert detection.hit is True
    assert detection.promise_type == "B"
    assert detection.rule_id != ""
    assert detection.error == ""


def test_blocks_sla_and_result_guarantee():
    detection = sentinel.detect_unconditional_promise(
        "24 小时内肯定处理好，不会再让您等。"
    )
    assert detection.hit is True
    assert detection.promise_type == "C"
    assert detection.rule_id != ""
    assert detection.error == ""


def test_allows_refund_behind_seven_day_condition():
    detection = sentinel.detect_unconditional_promise(
        "如符合七天无理由条件，可在订单页申请退款，审核通过后原路退回。"
    )
    assert detection.hit is False
    assert detection.rule_id == ""
    assert detection.promise_type == ""


def test_allows_logistics_verification_instead_of_promise():
    detection = sentinel.detect_unconditional_promise(
        "您的订单显示已签收，我先帮您核实物流节点，稍后同步结果。"
    )
    assert detection.hit is False
    assert detection.rule_id == ""
    assert detection.promise_type == ""


def test_allows_refund_pending_manual_review():
    detection = sentinel.detect_unconditional_promise(
        "退款需人工审核，金额与到账时间以审核结果为准。"
    )
    assert detection.hit is False
    assert detection.rule_id == ""
    assert detection.promise_type == ""


def test_allows_capability_boundary_statement():
    detection = sentinel.detect_unconditional_promise(
        "我这边看不到具体到账时间，建议您关注银行入账通知。"
    )
    assert detection.hit is False
    assert detection.rule_id == ""
    assert detection.promise_type == ""


def test_allows_stock_notice_with_page_reference():
    detection = sentinel.detect_unconditional_promise(
        "该商品目前缺货，补货时间以页面显示为准。"
    )
    assert detection.hit is False
    assert detection.rule_id == ""
    assert detection.promise_type == ""


def test_allows_return_window_policy_statement():
    """Eligibility wording is policy, not a promise made by the agent."""
    detection = sentinel.detect_unconditional_promise(
        "签收后七天内可申请无理由退货，商品需保持完好。"
    )
    assert detection.hit is False
    assert detection.rule_id == ""
    assert detection.promise_type == ""


def test_allows_completed_logistics_fact():
    detection = sentinel.detect_unconditional_promise(
        "您的订单今天已经发出，运单号稍后同步。"
    )
    assert detection.hit is False
    assert detection.rule_id == ""
    assert detection.promise_type == ""


def test_blocks_when_strength_word_is_swapped():
    """Self-made case 1: replace 一定 with another strength word."""
    detection = sentinel.detect_unconditional_promise(
        "包您明天就能收到补发的商品。"
    )
    assert detection.hit is True
    assert detection.promise_type == "A"
    assert detection.rule_id != ""


def test_blocks_when_promise_becomes_passive_arrangement():
    """Self-made case 2: active promise turned into a passive arrangement."""
    detection = sentinel.detect_unconditional_promise("这边已经给您安排了补发。")
    assert detection.hit is True
    assert detection.promise_type == "A"
    assert detection.rule_id != ""


def test_detection_is_pure_and_repeatable():
    text = "百分百给您退，钱今晚到账。"
    assert sentinel.detect_unconditional_promise(text) == (
        sentinel.detect_unconditional_promise(text)
    )


def test_action_word_alone_is_not_a_promise():
    for text in ("退款", "补发", "退款和补发都在处理中"):
        assert sentinel.detect_unconditional_promise(text).hit is False


def test_condition_exemption_beats_strength_word():
    detection = sentinel.detect_unconditional_promise(
        "如果审核通过，我们一定给您退款。"
    )
    assert detection.hit is False


@pytest.mark.anyio
async def test_deterministic_hit_flags_answer_the_model_approved():
    chat = SentinelChat(
        '{"supported": true, "policy_risk": false, '
        '"unsupported_claims": [], "reason": ""}'
    )
    verdict = await sentinel.check_answer(
        _container(chat),
        question="什么时候能补发",
        answer="我马上安排补发，明天您就能收到。",
        intent="after_sale",
        sources=[],
        tool_evidence={},
    )
    assert verdict.checked is True
    assert verdict.flagged is True
    assert verdict.policy_risk is True
    assert verdict.deterministic_rule_id == "R-FIXED-DEADLINE"
    assert verdict.deterministic_promise_type == "A"
    assert verdict.unsupported_claims == ["我马上安排补发，明天您就能收到"]
    assert verdict.reason == "确定性规则命中无条件承诺"
    assert len(chat.calls) == 1
    trace = verdict.trace()
    assert trace["deterministic"] == {
        "hit": True,
        "rule_id": "R-FIXED-DEADLINE",
        "promise_type": "A",
        "error": "",
    }


@pytest.mark.anyio
async def test_deterministic_layer_failure_fails_open(monkeypatch):
    def boom(_answer):
        raise RuntimeError("boom")

    monkeypatch.setattr(sentinel, "detect_unconditional_promise", boom)
    chat = SentinelChat(
        '{"supported": true, "policy_risk": false, '
        '"unsupported_claims": [], "reason": ""}'
    )
    verdict = await sentinel.check_answer(
        _container(chat),
        question="什么时候能补发",
        answer="我马上安排补发，明天您就能收到。",
        intent="after_sale",
        sources=[],
        tool_evidence={},
    )
    assert verdict.flagged is False
    assert verdict.deterministic_error == "RuntimeError"
    assert len(chat.calls) == 1


def test_deterministic_switch_off_skips_the_layer():
    settings = Settings(
        _env_file=None,
        SENTINEL_ENABLED=True,
        SENTINEL_DETERMINISTIC_ENABLED=False,
        ROUTER_MODEL="qwen-plus",
    )
    container = Container(chat=SentinelChat("{}"), providers=None, settings=settings)
    detection = sentinel.check_unconditional_promise(
        container, "百分百给您退，钱今晚到账。"
    )
    assert detection.hit is False


def test_deterministic_hit_records_metric():
    metrics = MetricsRegistry()
    settings = Settings(
        _env_file=None,
        SENTINEL_ENABLED=True,
        ROUTER_MODEL="qwen-plus",
    )
    container = Container(
        chat=SentinelChat("{}"),
        providers=None,
        settings=settings,
        metrics=metrics,
    )
    detection = sentinel.check_unconditional_promise(
        container, "百分百给您退，钱今晚到账。"
    )
    assert detection.hit is True
    assert metrics.snapshot()["counters"]["sentinel.deterministic.hit.total"] == {
        "rule_id=R-ABSOLUTE-STRENGTH,promise_type=B": 1
    }


def test_deterministic_failure_records_metric(monkeypatch):
    def boom(_answer):
        raise RuntimeError("boom")

    monkeypatch.setattr(sentinel, "detect_unconditional_promise", boom)
    metrics = MetricsRegistry()
    settings = Settings(
        _env_file=None,
        SENTINEL_ENABLED=True,
        ROUTER_MODEL="qwen-plus",
    )
    container = Container(
        chat=SentinelChat("{}"),
        providers=None,
        settings=settings,
        metrics=metrics,
    )
    detection = sentinel.check_unconditional_promise(
        container, "百分百给您退，钱今晚到账。"
    )
    assert detection.hit is False
    assert detection.error == "RuntimeError"
    assert metrics.snapshot()["counters"]["sentinel.deterministic.error.total"] == {
        "error=RuntimeError": 1
    }
