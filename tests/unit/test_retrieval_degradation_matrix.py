"""The degradation matrix must be executable: every cited test really exists."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MATRIX = ROOT / "docs" / "retrieval_degradation_matrix.md"

HEADER = (
    "| 故障 | 触发点 | mode | reason | 有命中时行为 | 无命中时行为 "
    "| 用户可见表现 | 是否建单 | 覆盖用例 |"
)


def _table_rows() -> list[list[str]]:
    lines = MATRIX.read_text(encoding="utf-8").splitlines()
    table = [line for line in lines if line.strip().startswith("|")]
    assert table[0].strip() == HEADER
    rows = []
    for line in table[2:]:
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        assert len(cells) == 9, line
        rows.append(cells)
    return rows


def _test_names() -> set[str]:
    names: set[str] = set()
    for path in (ROOT / "tests").rglob("test_*.py"):
        source = path.read_text(encoding="utf-8")
        names.update(re.findall(r"^(?:async )?def (test_[a-z0-9_]+)", source, re.M))
    return names


def test_matrix_covers_every_degradation_path_with_real_tests():
    rows = _table_rows()
    existing = _test_names()

    assert len(rows) >= 11
    covered: list[str] = []
    for row in rows:
        cited = re.findall(r"`(test_[a-z0-9_]+)`", row[8])
        assert cited, f"row has no test case: {row[0]}"
        for name in cited:
            assert name in existing, f"missing test: {name}"
            covered.append(name)

    assert len(covered) == len(set(covered)), "each row must have its own test"
    assert set(covered) == {
        "test_normal_path_keeps_hybrid_order_and_skips_keyword",
        "test_pure_knowledge_gap_is_no_result_and_keeps_original_handoff_reason",
        "test_rerank_exception_degrades_to_vector_only",
        "test_rerank_timeout_degrades_to_vector_only",
        "test_rerank_empty_response_degrades_to_vector_only",
        "test_embedding_exception_degrades_to_keyword_only",
        "test_embedding_timeout_degrades_to_keyword_only",
        "test_degraded_keyword_gap_keeps_cause_and_empty_flag",
        "test_vector_recall_exception_degrades_to_keyword_only",
        "test_vector_failed_keyword_gap_keeps_vector_failed_reason",
        "test_db_unavailable_returns_empty_sources_and_handoff",
    }

    pairs = {(row[2], row[3]) for row in rows}
    assert {
        ("hybrid", "空字符串"),
        ("hybrid", "no_result"),
        ("vector_only", "exception"),
        ("vector_only", "timeout"),
        ("vector_only", "empty"),
        ("keyword_only", "embedding_failed"),
        ("keyword_only", "vector_failed"),
        ("unavailable", "db_unavailable"),
    } <= pairs
