"""Parent-child retrieval: child recall -> rerank -> parent expansion -> dedupe."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ProviderTimeoutError
from app.core.metrics import MetricsRegistry
from app.db.models import (
    KnowledgeDocumentVersion,
    KnowledgeParent,
    KnowledgeSource,
)
from app.db.repositories import rag as rag_repo
from app.rag.embeddings import EmbeddingProvider
from app.rag.rerank import RerankProvider
from app.schemas.knowledge import RetrievalResult, SourceCitation

logger = logging.getLogger(__name__)

MAX_CONTEXT_CHARS = 12_000

RETRIEVAL_MODE_HYBRID = "hybrid"
RETRIEVAL_MODE_VECTOR_ONLY = "vector_only"

DEGRADE_REASON_EXCEPTION = "exception"
DEGRADE_REASON_TIMEOUT = "timeout"
DEGRADE_REASON_EMPTY = "empty"

RERANK_DEGRADED_METRIC = "rag.rerank.degraded.total"


@dataclass
class Providers:
    embeddings: EmbeddingProvider
    rerank: RerankProvider
    metrics: MetricsRegistry | None = None

    def metrics_registry(self) -> MetricsRegistry | None:
        """Return the registry used for retrieval metrics.

        The container wires the registry into the rerank provider; an explicit
        ``metrics`` field wins when a caller (or a test) wants its own.
        """
        if self.metrics is not None:
            return self.metrics
        return getattr(self.rerank, "metrics", None)


@dataclass
class RetrievalOutcome(RetrievalResult):
    """Retrieval result plus the audit fields of the rerank stage."""

    retrieval_mode: str = RETRIEVAL_MODE_HYBRID
    degraded_reason: str = ""


@dataclass
class ChunkCandidate:
    chunk_id: int
    parent_id: int
    content: str
    score: float


def expand_parents(
    candidates: list[ChunkCandidate],
    parents: dict[int, KnowledgeParent],
    sources: dict[int, KnowledgeSource],
    versions: dict[int, KnowledgeDocumentVersion],
    max_context_chars: int = MAX_CONTEXT_CHARS,
    *,
    retrieval_mode: str = RETRIEVAL_MODE_HYBRID,
    degraded_reason: str = "",
) -> RetrievalOutcome:
    """Deduplicate ranked children into unique parents and format citations.

    Child content never becomes the final answer context; only full parent text
    is returned. The first (best-ranked) child determines each parent's order.
    ``retrieval_mode`` / ``degraded_reason`` are carried through untouched so
    the caller can audit whether rerank ran or was skipped.
    """
    seen: set[int] = set()
    ordered: list[tuple[KnowledgeParent, ChunkCandidate]] = []
    for candidate in candidates:
        if candidate.parent_id in seen:
            continue
        parent = parents.get(candidate.parent_id)
        if parent is None:
            continue
        seen.add(candidate.parent_id)
        ordered.append((parent, candidate))

    if max_context_chars <= 0:
        raise ValueError("max_context_chars must be positive")

    citations: list[SourceCitation] = []
    blocks: list[str] = []
    context_chars = 0
    for parent, child in ordered:
        source = sources.get(parent.source_id)
        title = source.name if source else "未知来源"
        uri = source.source_uri if source else ""
        kb_type = source.kb_type if source else ""
        version = versions.get(parent.document_version_id)
        block = f"【{title}】\n{parent.content.strip()}"
        separator_chars = 2 if blocks else 0
        available = max_context_chars - context_chars - separator_chars
        if available <= 0:
            break
        if len(block) > available:
            block = block[:available].rstrip()
            if not block:
                break

        citations.append(
            SourceCitation(
                title=title,
                source_uri=uri,
                kb_type=kb_type,
                parent_id=parent.id,
                chunk_id=child.chunk_id,
                score=round(child.score, 6),
                document_version_id=parent.document_version_id,
                file_name=version.pdf_file if version else "",
                checksum=version.checksum if version else "",
                page_start=parent.page_start,
                page_end=parent.page_end,
                section_path=parent.section_path,
            )
        )
        blocks.append(block)
        context_chars += separator_chars + len(block)
        if len(block) < len(f"【{title}】\n{parent.content.strip()}"):
            break

    return RetrievalOutcome(
        sources=citations,
        context="\n\n".join(blocks),
        parent_ids=[citation.parent_id for citation in citations],
        retrieval_mode=retrieval_mode,
        degraded_reason=degraded_reason,
    )


def _degraded_fallback(
    providers: Providers,
    candidates: list[ChunkCandidate],
    expected: int,
    reason: str,
    started_at: float,
) -> tuple[list[ChunkCandidate], str]:
    """Return vector order unchanged and record why rerank was skipped."""
    elapsed_ms = (time.monotonic() - started_at) * 1000
    logger.warning(
        "rerank degraded to vector_only: reason=%s elapsed_ms=%.1f "
        "recalled=%d expected=%d",
        reason,
        elapsed_ms,
        len(candidates),
        expected,
    )
    metrics = providers.metrics_registry()
    if metrics is not None:
        metrics.increment(RERANK_DEGRADED_METRIC, reason=reason)
    return list(candidates[:expected]), reason


async def _rerank_candidates(
    providers: Providers,
    query: str,
    candidates: list[ChunkCandidate],
    rerank_k: int,
    expected: int,
) -> tuple[list[ChunkCandidate], str]:
    """Rerank candidates, falling back to vector order on any rerank failure.

    Only the rerank call is guarded here: an exception, a timeout, an empty
    response or fewer hits than requested all degrade the whole query. Mixing
    partial rerank output with vector order is deliberately not attempted,
    because it would blur which chunks were actually re-scored.
    """
    started_at = time.monotonic()
    try:
        hits = await providers.rerank.rerank(
            query, [c.content for c in candidates], rerank_k
        )
    except (ProviderTimeoutError, TimeoutError):
        return _degraded_fallback(
            providers, candidates, expected, DEGRADE_REASON_TIMEOUT, started_at
        )
    except Exception:  # noqa: BLE001 - a broken rerank must not fail the answer
        return _degraded_fallback(
            providers, candidates, expected, DEGRADE_REASON_EXCEPTION, started_at
        )

    if len(hits) < expected:
        return _degraded_fallback(
            providers, candidates, expected, DEGRADE_REASON_EMPTY, started_at
        )

    ranked: list[ChunkCandidate] = []
    for hit in sorted(hits, key=lambda h: h.score, reverse=True):
        if 0 <= hit.index < len(candidates):
            ranked.append(replace(candidates[hit.index], score=hit.score))
    if len(ranked) < expected:
        return _degraded_fallback(
            providers, candidates, expected, DEGRADE_REASON_EMPTY, started_at
        )
    return ranked, ""


async def retrieve_parent_context(
    session: AsyncSession,
    query: str,
    kb_type: str,
    providers: Providers,
    recall_k: int = 12,
    rerank_k: int = 5,
    max_context_chars: int = MAX_CONTEXT_CHARS,
) -> RetrievalOutcome:
    """Run the full online retrieval pipeline for ``query`` against ``kb_type``.

    Rerank is best-effort: its failure degrades this query to vector order
    (``vector_only``) instead of failing the answer. Recall and embedding
    failures are not caught here and keep propagating to the caller.
    """
    vector = await providers.embeddings.embed_query(query)
    recalled = await rag_repo.vector_recall(session, vector, kb_type, recall_k)
    if not recalled:
        return RetrievalOutcome()

    candidates = [
        ChunkCandidate(chunk_id=chunk.id, parent_id=chunk.parent_id, content=chunk.content, score=score)
        for chunk, score in recalled
    ]
    expected = min(rerank_k, len(candidates))
    ranked, degraded_reason = await _rerank_candidates(
        providers, query, candidates, rerank_k, expected
    )
    retrieval_mode = (
        RETRIEVAL_MODE_VECTOR_ONLY if degraded_reason else RETRIEVAL_MODE_HYBRID
    )

    parent_ids = [c.parent_id for c in ranked]
    parents = await rag_repo.get_parents_by_ids(session, parent_ids)
    source_ids = [p.source_id for p in parents.values()]
    sources = await rag_repo.get_sources_by_ids(session, source_ids)
    version_ids = [
        p.document_version_id
        for p in parents.values()
        if p.document_version_id is not None
    ]
    versions = await rag_repo.get_versions_by_ids(session, version_ids)

    return expand_parents(
        ranked,
        parents,
        sources,
        versions,
        max_context_chars=max_context_chars,
        retrieval_mode=retrieval_mode,
        degraded_reason=degraded_reason,
    )
