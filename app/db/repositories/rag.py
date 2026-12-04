"""Repository for knowledge sources, parents, and chunks."""

from __future__ import annotations

import re

from sqlalchemy import or_, select
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeParent,
    KnowledgeSource,
)

# Deliberately tiny: no tokenizer dependency, no dictionary maintenance.
# Chinese runs are cut into overlapping two-character grams (Chinese words are
# mostly two characters), Latin/digit runs are kept as whole tokens.
_TERM_RUN = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_STOPWORDS = frozenset(
    {
        "的", "了", "吗", "呢", "吧", "啊", "是", "我", "你", "他", "她",
        "它", "请", "请问", "麻烦", "一下", "怎么", "如何", "什么", "哪些",
        "哪个", "可以", "能否", "需要", "是否", "这个", "那个", "这款",
        "那款", "以及", "或者", "还有", "就是", "在吗",
    }
)
MAX_KEYWORD_TERMS = 8
_CONNECTION_ERROR_NAMES = frozenset({"OperationalError", "InterfaceError"})


def is_db_connection_error(error: BaseException) -> bool:
    """True only for connection-layer database failures.

    Business query errors (bad SQL, missing column, constraint violations) must
    keep propagating; they are bugs, not an unavailable database.
    """
    if isinstance(error, (OperationalError, InterfaceError)):
        return True
    if type(error).__name__ in _CONNECTION_ERROR_NAMES:
        return True
    original = getattr(error, "orig", None)
    return type(original).__name__ in _CONNECTION_ERROR_NAMES


def keyword_terms(query: str) -> list[str]:
    """Split ``query`` into at most eight deterministic match terms."""
    terms: list[str] = []
    for run in _TERM_RUN.findall(query or ""):
        if run.isascii():
            token = run.strip("_").lower()
            if len(token) >= 2 and token not in _STOPWORDS:
                terms.append(token)
            continue
        if len(run) < 2:
            continue
        if len(run) == 2:
            if run not in _STOPWORDS:
                terms.append(run)
            continue
        for index in range(len(run) - 1):
            gram = run[index : index + 2]
            if gram not in _STOPWORDS:
                terms.append(gram)
    unique: list[str] = []
    for term in terms:
        if term not in unique:
            unique.append(term)
        if len(unique) >= MAX_KEYWORD_TERMS:
            break
    return unique


async def vector_recall(
    session: AsyncSession,
    vector: list[float],
    kb_type: str,
    k: int = 12,
) -> list[tuple[KnowledgeChunk, float]]:
    """Return the ``k`` nearest child chunks by cosine similarity.

    The caller reranks these children; they must never be used directly as the
    final answer context.
    """
    distance = KnowledgeChunk.embedding.cosine_distance(vector)
    stmt = (
        select(KnowledgeChunk, distance.label("distance"))
        .join(KnowledgeParent, KnowledgeParent.id == KnowledgeChunk.parent_id)
        .join(KnowledgeSource, KnowledgeSource.id == KnowledgeParent.source_id)
        .join(
            KnowledgeDocumentVersion,
            KnowledgeDocumentVersion.id == KnowledgeChunk.document_version_id,
        )
        .join(
            KnowledgeDocument,
            KnowledgeDocument.id == KnowledgeDocumentVersion.document_id,
        )
        .where(
            KnowledgeSource.kb_type == kb_type,
            KnowledgeSource.document_id == KnowledgeDocument.id,
            KnowledgeDocument.current_version_id == KnowledgeChunk.document_version_id,
            KnowledgeDocumentVersion.status == "published",
            KnowledgeDocument.deleted_at.is_(None),
            KnowledgeParent.document_version_id == KnowledgeChunk.document_version_id,
        )
        .order_by(distance)
        .limit(k)
    )
    rows = (await session.execute(stmt)).all()
    return [(chunk, 1.0 - float(distance)) for chunk, distance in rows]


async def keyword_recall(
    session: AsyncSession,
    query: str,
    kb_type: str,
    k: int = 5,
) -> list[tuple[KnowledgeChunk, float]]:
    """Return up to ``k`` child chunks containing literal query terms.

    The score is ``matched_terms / total_terms``; chunks matching no term are
    dropped and ties break on chunk id so the order is deterministic. The SQL
    filters deliberately mirror :func:`vector_recall` (kb_type, current
    published version, soft-delete) so parent expansion works unchanged.
    """
    terms = keyword_terms(query)
    if not terms:
        return []
    matches = or_(
        *[KnowledgeChunk.content.ilike(f"%{term}%") for term in terms]
    )
    stmt = (
        select(KnowledgeChunk)
        .join(KnowledgeParent, KnowledgeParent.id == KnowledgeChunk.parent_id)
        .join(KnowledgeSource, KnowledgeSource.id == KnowledgeParent.source_id)
        .join(
            KnowledgeDocumentVersion,
            KnowledgeDocumentVersion.id == KnowledgeChunk.document_version_id,
        )
        .join(
            KnowledgeDocument,
            KnowledgeDocument.id == KnowledgeDocumentVersion.document_id,
        )
        .where(
            KnowledgeSource.kb_type == kb_type,
            KnowledgeSource.document_id == KnowledgeDocument.id,
            KnowledgeDocument.current_version_id == KnowledgeChunk.document_version_id,
            KnowledgeDocumentVersion.status == "published",
            KnowledgeDocument.deleted_at.is_(None),
            KnowledgeParent.document_version_id == KnowledgeChunk.document_version_id,
            matches,
        )
        .order_by(KnowledgeChunk.id)
    )
    chunks = list((await session.execute(stmt)).scalars().all())
    scored: list[tuple[KnowledgeChunk, float]] = []
    for chunk in chunks:
        content = (chunk.content or "").lower()
        hits = sum(1 for term in terms if term in content)
        if hits:
            scored.append((chunk, hits / len(terms)))
    scored.sort(key=lambda item: (-item[1], item[0].id))
    return scored[:k]


async def get_parents_by_ids(
    session: AsyncSession, parent_ids: list[int]
) -> dict[int, KnowledgeParent]:
    if not parent_ids:
        return {}
    stmt = select(KnowledgeParent).where(KnowledgeParent.id.in_(parent_ids))
    parents = (await session.execute(stmt)).scalars().all()
    return {p.id: p for p in parents}


async def get_source_by_id(
    session: AsyncSession, source_id: int
) -> KnowledgeSource | None:
    return await session.get(KnowledgeSource, source_id)


async def get_sources_by_ids(
    session: AsyncSession, source_ids: list[int]
) -> dict[int, KnowledgeSource]:
    if not source_ids:
        return {}
    stmt = select(KnowledgeSource).where(KnowledgeSource.id.in_(source_ids))
    sources = (await session.execute(stmt)).scalars().all()
    return {s.id: s for s in sources}


async def get_versions_by_ids(
    session: AsyncSession, version_ids: list[int]
) -> dict[int, KnowledgeDocumentVersion]:
    if not version_ids:
        return {}
    stmt = select(KnowledgeDocumentVersion).where(
        KnowledgeDocumentVersion.id.in_(version_ids)
    )
    versions = (await session.execute(stmt)).scalars().all()
    return {version.id: version for version in versions}
