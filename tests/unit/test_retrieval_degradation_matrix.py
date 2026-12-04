"""The degradation matrix must be executable: every cited test really exists."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MATRIX = ROOT / "docs" / "retrieval_degradation_matrix.md"

RETRIEVAL_HEADER = (
    "| 故障 | 触发点 | mode | reason | 有命中时行为 | 无命中时行为 "
    "| 用户可见表现 | 是否建单 | 覆盖用例 |"
)
TOOL_HEADER = (
    "| 故障 | 工具 | 文案 | reason | tool_evidence | 是否建单 | 覆盖用例 |"
)

TOOL_TESTS = {
    "test_order_tool_db_connection_failure_uses_query_service_unavailable",
    "test_order_list_db_connection_failure_uses_query_service_unavailable",
    "test_after_sale_tool_db_connection_failure_uses_query_service_unavailable",
    "test_catalog_tool_db_connection_failure_uses_query_service_unavailable",
    "test_order_tool_non_connection_failure_keeps_knowledge_gap",
    "test_after_sale_tool_non_connection_failure_keeps_knowledge_gap",
    "test_catalog_tool_non_connection_failure_keeps_knowledge_gap",
}


def _section(start: str, end: str | None = None) -> list[str]:
    text = MATRIX.read_text(encoding="utf-8")
    part = text.split(start, 1)[1]
    if end is not None:
        part = part.split(end, 1)[0]
    return part.splitlines()


def _table_rows(lines: list[str], header: str, width: int) -> list[list[str]]:
    table = [line.strip() for line in lines if line.strip().startswith("|")]
    assert table[0] == header
    rows = []
    for line in table[2:]:
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        assert len(cells) == width, line
        rows.append(cells)
    return rows


def _test_names() -> set[str]:
    names: set[str] = set()
    for path in (ROOT / "tests").rglob("test_*.py"):
        source = path.read_text(encoding="utf-8")
        names.update(re.findall(r"^(?:async )?def (test_[a-z0-9_]+)", source, re.M))
    return names


def test_matrix_covers_every_degradation_path_with_real_tests():
    retrieval = _table_rows(
        _section("## 表一：检索层", "## 表二：工具层"),
        RETRIEVAL_HEADER,
        9,
    )
    tools = _table_rows(
        _section("## 表二：工具层"),
        TOOL_HEADER,
        7,
    )
    existing = _test_names()

    assert len(retrieval) == 11
    assert len(tools) >= 3
    assert len(tools) == 7

    all_cited: list[str] = []
    for row in retrieval:
        cited = re.findall(r"`(test_[a-z0-9_]+)`", row[8])
        assert len(cited) == 1, f"retrieval row must cite exactly one test: {row[0]}"
        assert cited[0] in existing, f"missing test: {cited[0]}"
        all_cited.append(cited[0])
    for row in tools:
        cited = re.findall(r"`(test_[a-z0-9_]+)`", row[6])
        assert len(cited) == 1, f"tool row must cite exactly one test: {row[0]}"
        assert cited[0] in existing, f"missing test: {cited[0]}"
        all_cited.append(cited[0])

    assert len(all_cited) == len(set(all_cited)), "each row must have its own test"
    assert set(all_cited[11:]) == TOOL_TESTS
    assert {row[1] for row in tools} >= {"订单（单笔）", "售后", "价格库存"}

    assert sum("数据库连接失败" == row[0] for row in tools) == 4
    assert sum("非连接异常" == row[0] for row in tools) == 3
    for row in tools:
        if row[0] == "数据库连接失败":
            assert row[2].startswith("查询服务暂时不可用")
            assert row[3] == "查询服务暂时不可用，已转人工"
            assert "db_unavailable" in row[4]
        else:
            assert "暂时找不到" in row[2]
            assert row[3] == "工具查询失败"
            assert "db_unavailable" not in row[4]

    pairs = {(row[2], row[3]) for row in retrieval}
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
