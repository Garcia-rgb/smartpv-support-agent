"""Identity-preserving, permission-safe SmartPV knowledge-base rebuild service.

Design invariants:
1. Never merge, inherit, or restore DocumentAccessGrant rows by filename, path, or order.
2. Never delete documents outside the explicit staged batch (uploads/other docs/reviews stay).
3. Same checksum + compatible scope updates in place, preserving SourceDocument.id and grants.
4. Cited DocumentChunk IDs (Message.citations / ServiceCase.citations) are strictly preserved
   via unambiguous (page, content, occurrence) matching; unmappable citations fail the batch.
5. Truly new unambiguous documents default to private with zero inherited grants.
6. All I/O, chunking, embedding, and validation finish before opening the write transaction.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select, text

from ..models import (
    DocumentAccessGrant,
    DocumentChunk,
    Message,
    ServiceCase,
    SourceDocument,
    new_id,
)
from .documents import PageText, chunk_pages
from .knowledge_base import SMARTPV_CORPUS_ID, load_smartpv_corpus_documents

logger = logging.getLogger(__name__)


class KBRebuildConflictError(ValueError):
    """Sanitized conflict error raised when an index rebuild cannot preserve identity/ACL."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.user_message = message
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class StagedChunk:
    position: int
    page: int | None
    content: str
    metadata: dict[str, Any]
    embedding: tuple[float, ...]


@dataclass(frozen=True)
class StagedDocument:
    filename: str
    checksum: str
    sections_count: int
    chunks: tuple[StagedChunk, ...]


@dataclass(frozen=True)
class KBRebuildReport:
    documents_created: int
    documents_updated: int
    documents_skipped: int
    sections: int
    chunks_created: int
    chunks_updated: int
    chunks_deleted: int
    cache_invalidated: bool | None = None

    def as_dict(self) -> dict[str, int | bool | None]:
        return {
            "documents_created": self.documents_created,
            "documents_updated": self.documents_updated,
            "documents_skipped": self.documents_skipped,
            "sections": self.sections,
            "chunks_created": self.chunks_created,
            "chunks_updated": self.chunks_updated,
            "chunks_deleted": self.chunks_deleted,
            "cache_invalidated": self.cache_invalidated,
        }


def _validate_vector(vec: Any, expected_dimension: int) -> tuple[float, ...]:
    if not isinstance(vec, (list, tuple)) or len(vec) != expected_dimension:
        raise KBRebuildConflictError(
            "KB_VECTOR_DIMENSION_MISMATCH",
            f"生成向量维度与目标配置不一致（期望 {expected_dimension}）。",
        )
    out: list[float] = []
    for val in vec:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise KBRebuildConflictError(
                "KB_VECTOR_INVALID",
                "生成向量包含非有限数值，已拒绝写入。",
            )
        out.append(float(val))
    return tuple(out)


async def prepare_staged_smartpv_documents(
    source: Path,
    *,
    include_restricted: bool,
    chunk_size: int,
    overlap: int,
    backend: Any,
    expected_dimension: int,
) -> list[StagedDocument]:
    """Read once, chunk, validate, and embed the full corpus BEFORE touching any database row."""
    if not source.is_dir():
        raise ValueError(f"知识库目录不存在：{source}")
    loaded_docs = load_smartpv_corpus_documents(source, include_restricted=include_restricted)
    if not loaded_docs:
        raise ValueError("语料目录解析为空，已拒绝导入或重置。")

    seen_checksums: dict[str, str] = {}
    staged: list[StagedDocument] = []
    for doc in sorted(loaded_docs, key=lambda item: str(item.source_path)):
        digest = doc.checksum
        if digest in seen_checksums:
            raise KBRebuildConflictError(
                "KB_INPUT_DUPLICATE_CHECKSUM",
                "本批输入包含内容校验值完全相同的重复文件，已整批拒绝。",
            )
        seen_checksums[digest] = doc.filename

        pending: list[tuple[dict[str, Any], PageText]] = []
        for section in doc.sections:
            pieces = chunk_pages(
                [PageText(page=section.page_start, text=section.content)],
                chunk_size,
                overlap,
            )
            pending.extend((dict(section.metadata), piece) for piece in pieces)
        if not pending:
            continue

        vectors = await backend.embed_async([piece.text for _, piece in pending])
        if len(vectors) != len(pending):
            raise KBRebuildConflictError(
                "EMBEDDING_COUNT_MISMATCH",
                "向量返回数量与片段数量不一致，已整批拒绝。",
            )

        staged_chunks: list[StagedChunk] = []
        for pos, ((meta, piece), vec) in enumerate(zip(pending, vectors, strict=True)):
            validated_vec = _validate_vector(vec, expected_dimension)
            staged_chunks.append(
                StagedChunk(
                    position=pos,
                    page=piece.page,
                    content=piece.text,
                    metadata=meta,
                    embedding=validated_vec,
                )
            )
        staged.append(
            StagedDocument(
                filename=doc.filename,
                checksum=digest,
                sections_count=len(doc.sections),
                chunks=tuple(staged_chunks),
            )
        )

    if not staged:
        raise ValueError("语料切块结果为空，已拒绝导入或重置。")
    return staged


def _extract_cited_chunk_ids(rows: list[Any]) -> set[str]:
    cited: set[str] = set()
    for citations in rows:
        if not isinstance(citations, list):
            continue
        for item in citations:
            if isinstance(item, dict):
                cid = item.get("chunk_id")
                if cid:
                    cited.add(str(cid))
    return cited


async def _load_all_cited_chunk_ids(db: Any) -> set[str]:
    msg_rows = (await db.execute(select(Message.citations))).scalars().all()
    case_rows = (await db.execute(select(ServiceCase.citations))).scalars().all()
    return _extract_cited_chunk_ids(list(msg_rows)) | _extract_cited_chunk_ids(list(case_rows))


def _is_corpus_scope_compatible(existing_chunks: list[DocumentChunk]) -> bool:
    """Require non-empty existing chunks strictly belonging to SMARTPV_CORPUS_ID."""
    if not existing_chunks:
        return False
    for chunk in existing_chunks:
        meta = chunk.chunk_metadata
        if not isinstance(meta, dict):
            return False
        cid = meta.get("corpus_id")
        if not isinstance(cid, str) or cid != SMARTPV_CORPUS_ID:
            return False
    return True


def _chunk_identity_key(
    page: int | None,
    content: str,
    meta: dict[str, Any] | None,
) -> tuple[int | None, str, str, bool]:
    """Per-chunk identity key binding page, exact text, section_title, and restricted flag."""
    m = meta if isinstance(meta, dict) else {}
    sec_title = str(m.get("section_title") or "")
    restricted = bool(m.get("restricted") is True)
    return (page, content, sec_title, restricted)


def _match_chunks_preserving_citations(
    existing_chunks: list[DocumentChunk],
    staged_chunks: tuple[StagedChunk, ...],
    cited_ids: set[str],
) -> tuple[dict[int, DocumentChunk], list[DocumentChunk]]:
    """Require strict, unique 1-to-1 identity mapping; refuse re-chunking, splits & ambiguity.

    Protects disabled/visibility flags on every chunk (even uncited ones), preserves
    existing chunk IDs verbatim, rejects any restricted-scope change per chunk, and
    retains KB_CITATION_REMAP_DENIED when cited chunks cannot be preserved identically.
    """
    existing_by_key: dict[tuple[int | None, str, str, bool], DocumentChunk] = {}
    for ch in existing_chunks:
        key = _chunk_identity_key(ch.page, ch.content, ch.chunk_metadata)
        if key in existing_by_key:
            raise KBRebuildConflictError(
                "KB_CHUNK_REMAP_AMBIGUOUS",
                "既有文档存在重复片段身份键，无法无歧义映射，已整批拒绝。",
            )
        existing_by_key[key] = ch

    staged_by_key: dict[tuple[int | None, str, str, bool], int] = {}
    for idx, st in enumerate(staged_chunks):
        key = _chunk_identity_key(st.page, st.content, st.metadata)
        if key in staged_by_key:
            raise KBRebuildConflictError(
                "KB_CHUNK_REMAP_AMBIGUOUS",
                "新切块结果存在重复片段身份键，无法无歧义映射，已整批拒绝。",
            )
        staged_by_key[key] = idx

    # Preserve exact historical-citation rejection semantics first.
    for key, ch in existing_by_key.items():
        if ch.id in cited_ids and key not in staged_by_key:
            raise KBRebuildConflictError(
                "KB_CITATION_REMAP_DENIED",
                "重建导致已被历史会话或工单引用的片段无法无歧义保留，"
                "已整批拒绝；请先保留原文档或走版本化重建流程。",
            )

    # Check per-chunk restricted scope (NOT coarse any(restricted)).
    old_restricted = {k for k in existing_by_key if k[3]}
    new_restricted = {k for k in staged_by_key if k[3]}
    if old_restricted != new_restricted:
        raise KBRebuildConflictError(
            "KB_RESTRICTED_SCOPE_CHANGED",
            "检测到同文档逐片段受限范围变化，已整批拒绝以保护权限边界。",
        )

    # Strict 1-to-1 conservative mapping: refuse splits, merges, overlap shifts & uncited drops.
    if set(existing_by_key.keys()) != set(staged_by_key.keys()):
        raise KBRebuildConflictError(
            "KB_CHUNK_REMAP_UNSAFE",
            "重建导致片段拆分、合并、重叠或内容范围变化，无法保证停用与可见性边界；"
            "已整批拒绝，请改用版本化重建流程。",
        )

    staged_to_existing: dict[int, DocumentChunk] = {
        st_idx: existing_by_key[key] for key, st_idx in staged_by_key.items()
    }
    return staged_to_existing, []


def _merge_chunk_metadata(
    new_meta: dict[str, Any],
    *,
    existing_meta: dict[str, Any] | None,
    embedding_signature: str,
    default_visibility: str = "private",
) -> dict[str, Any]:
    merged = {**new_meta}
    # Never auto-expand visibility, re-enable disabled chunks, or alter restricted/corpus_id.
    if existing_meta is not None:
        merged["visibility"] = existing_meta.get("visibility", "private")
        if "enabled" in existing_meta:
            merged["enabled"] = existing_meta["enabled"]
        merged["restricted"] = existing_meta.get("restricted") is True
        merged["corpus_id"] = existing_meta.get("corpus_id")
    else:
        merged["visibility"] = default_visibility
    merged["embedding_signature"] = embedding_signature
    return merged


async def apply_staged_kb_rebuild(
    session_factory: Any,
    staged: list[StagedDocument],
    *,
    reset: bool,
    is_pg: bool,
    expected_pg_db: str | None,
    embedding_signature: str,
) -> KBRebuildReport:
    """Apply a staged KB rebuild in ONE transaction, preserving identity, grants & citations."""
    # Guard against duplicate checksums even when callers supply staged documents directly.
    seen_cs: set[str] = set()
    for item in staged:
        if item.checksum in seen_cs:
            raise KBRebuildConflictError(
                "KB_INPUT_DUPLICATE_CHECKSUM",
                "本批输入包含重复内容校验值，已整批拒绝。",
            )
        seen_cs.add(item.checksum)

    created_docs = 0
    updated_docs = 0
    skipped_docs = 0
    chunks_created = 0
    chunks_updated = 0
    chunks_deleted = 0
    total_sections = sum(item.sections_count for item in staged)

    async with session_factory() as db:
        if is_pg and reset:
            actual_db = str(
                (await db.execute(text("SELECT current_database()"))).scalar_one()
            ).strip()
            if not expected_pg_db or actual_db != expected_pg_db:
                raise KBRebuildConflictError(
                    "KB_TARGET_DB_MISMATCH",
                    "实际数据库连接目标与确认库名不一致，已整批拒绝。",
                )

        target_checksums = [item.checksum for item in staged]
        target_filenames = sorted({item.filename for item in staged})

        cs_stmt = select(SourceDocument).where(SourceDocument.checksum.in_(target_checksums))
        fn_stmt = select(SourceDocument).where(SourceDocument.filename.in_(target_filenames))
        if is_pg:
            cs_stmt = cs_stmt.with_for_update()
            fn_stmt = fn_stmt.with_for_update()

        existing_by_cs = {doc.checksum: doc for doc in (await db.scalars(cs_stmt)).all()}
        existing_by_fn_rows = (await db.scalars(fn_stmt)).all()
        docs_by_fn: dict[str, list[SourceDocument]] = defaultdict(list)
        for doc in existing_by_fn_rows:
            docs_by_fn[doc.filename].append(doc)

        cited_ids = await _load_all_cited_chunk_ids(db) if reset else set()

        for item in staged:
            existing_doc = existing_by_cs.get(item.checksum)
            if existing_doc is not None:
                if not reset:
                    skipped_docs += 1
                    continue

                # Same checksum: update IN PLACE keeping doc.id and existing grants untouched.
                # Verify existing grants are NOT modified/resurrected here.
                chunks_stmt = (
                    select(DocumentChunk)
                    .where(DocumentChunk.document_id == existing_doc.id)
                    .order_by(DocumentChunk.position, DocumentChunk.id)
                )
                if is_pg:
                    chunks_stmt = chunks_stmt.with_for_update()
                existing_chunks = list((await db.scalars(chunks_stmt)).all())

                if not _is_corpus_scope_compatible(existing_chunks):
                    raise KBRebuildConflictError(
                        "KB_IDENTITY_SCOPE_CONFLICT",
                        "同内容文档缺少可信来源域或属于其他权限域，禁止跨权限域原地重建。",
                    )

                # Reject ambiguous rename onto a filename already owned by another content hash.
                if existing_doc.filename != item.filename:
                    fn_conflicts = [
                        d for d in docs_by_fn.get(item.filename, []) if d.id != existing_doc.id
                    ]
                    if fn_conflicts:
                        raise KBRebuildConflictError(
                            "KB_FILENAME_CONTENT_CONFLICT",
                            "重命名目标文件名已存在其他内容文档，拒绝猜测性覆盖。",
                        )

                staged_to_existing, unmatched_existing = _match_chunks_preserving_citations(
                    existing_chunks,
                    item.chunks,
                    cited_ids,
                )

                if existing_doc.filename != item.filename:
                    existing_doc.filename = item.filename

                for st_idx, st_chunk in enumerate(item.chunks):
                    prev_chunk = staged_to_existing[st_idx]
                    prev_chunk.position = st_chunk.position
                    prev_chunk.embedding = list(st_chunk.embedding)
                    prev_chunk.chunk_metadata = _merge_chunk_metadata(
                        st_chunk.metadata,
                        existing_meta=prev_chunk.chunk_metadata,
                        embedding_signature=embedding_signature,
                    )
                    chunks_updated += 1

                if unmatched_existing:
                    drop_ids = [ch.id for ch in unmatched_existing]
                    await db.execute(delete(DocumentChunk).where(DocumentChunk.id.in_(drop_ids)))
                    chunks_deleted += len(drop_ids)

                updated_docs += 1
                continue

            # New checksum: NEVER inherit grants or guess replacement by filename.
            if docs_by_fn.get(item.filename):
                raise KBRebuildConflictError(
                    "KB_FILENAME_CONTENT_CONFLICT",
                    "检测到同名但内容校验值不同的已有文档，禁止按文件名合并或继承权限。",
                )

            new_doc = SourceDocument(
                id=new_id(),
                filename=item.filename,
                content_type="text/markdown",
                checksum=item.checksum,
            )
            db.add(new_doc)
            await db.flush()
            created_docs += 1

            for st_chunk in item.chunks:
                db.add(
                    DocumentChunk(
                        id=new_id(),
                        document_id=new_doc.id,
                        position=st_chunk.position,
                        page=st_chunk.page,
                        content=st_chunk.content,
                        chunk_metadata=_merge_chunk_metadata(
                            st_chunk.metadata,
                            existing_meta=None,
                            embedding_signature=embedding_signature,
                            default_visibility="private",
                        ),
                        embedding=list(st_chunk.embedding),
                    )
                )
                chunks_created += 1

            # Register into in-tx map so subsequent staged docs see it.
            existing_by_cs[item.checksum] = new_doc
            docs_by_fn[item.filename].append(new_doc)

        await db.commit()

    return KBRebuildReport(
        documents_created=created_docs,
        documents_updated=updated_docs,
        documents_skipped=skipped_docs,
        sections=total_sections,
        chunks_created=chunks_created,
        chunks_updated=chunks_updated,
        chunks_deleted=chunks_deleted,
    )


async def fetch_doc_grant_user_ids(db: Any, document_id: str) -> set[str]:
    """Read current authorized user IDs for one document (helper for audit/tests)."""
    rows = (
        await db.execute(
            select(DocumentAccessGrant.user_id).where(
                DocumentAccessGrant.document_id == document_id
            )
        )
    ).scalars().all()
    return {str(uid) for uid in rows}
