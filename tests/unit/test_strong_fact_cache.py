"""Strong facts bypass the curated FAQ cache before any lookup happens."""

from __future__ import annotations

import pytest

from app.services.semantic_cache import is_strong_fact, should_lookup

STATIC_CACHEABLE = [
    "签收后多久可以申请无理由退货？",
    "退款多久到账？",
    "退货退款多久到账？",
    "怎么申请退货？",
    "这款耳机蓝牙版本是多少？",
    "净化器适用面积多大？",
    "物流长时间不更新怎么办？",
]

ORAL_STRONG_FACTS = [
    "我买的那单到哪了",
    "帮我看看退款到账了吗",
    "这个现在卖多少钱",
    "这款还有现货吗",
]


@pytest.mark.parametrize("message", STATIC_CACHEABLE)
def test_static_faq_questions_remain_cacheable(message):
    assert is_strong_fact(message) is False
    assert should_lookup(message) is True


@pytest.mark.parametrize("message", ORAL_STRONG_FACTS)
def test_oral_strong_facts_skip_the_cache(message):
    assert is_strong_fact(message) is True
    assert should_lookup(message) is False


def test_mixed_return_window_question_is_treated_as_a_strong_fact():
    message = "七天无理由退货要多久到账"
    assert is_strong_fact(message) is True
    assert should_lookup(message) is False


def test_my_prefixed_static_questions_are_still_cacheable():
    for message in (
        "我的耳机可以退吗",
        "我的耳机蓝牙版本是多少？",
        "我的耳机保修多久？",
    ):
        assert is_strong_fact(message) is False, message
        assert should_lookup(message) is True, message


def test_my_prefixed_order_question_is_still_a_strong_fact():
    assert is_strong_fact("我的订单到哪了") is True
    assert should_lookup("我的订单到哪了") is False