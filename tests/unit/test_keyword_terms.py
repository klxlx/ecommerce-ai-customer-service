"""Literal keyword term extraction (no tokenizer dependency)."""

from __future__ import annotations

from app.db.repositories.rag import MAX_KEYWORD_TERMS, keyword_terms


def test_mixed_chinese_and_english_terms():
    terms = keyword_terms("iPhone 15 充电器怎么用")

    assert "iphone" in terms
    assert "15" in terms
    assert "充电" in terms
    # The polite question word must not become a match term.
    assert "怎么" not in terms
    assert len(terms) <= MAX_KEYWORD_TERMS


def test_terms_are_deduplicated_and_capped():
    terms = keyword_terms("退货退货退货退款退款退款运费运费运费")

    assert terms.count("退货") == 1
    assert len(terms) <= MAX_KEYWORD_TERMS


def test_empty_query_returns_no_terms():
    assert keyword_terms("") == []
    assert keyword_terms("   ") == []


def test_stopwords_only_return_no_terms():
    assert keyword_terms("请问") == []
    assert keyword_terms("怎么") == []


def test_single_chinese_character_is_ignored():
    assert keyword_terms("退") == []


def test_short_english_token_is_ignored():
    assert keyword_terms("a 发票") == ["发票"]
