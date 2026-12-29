"""导入本地 SmartPV Markdown 知识库（原地身份保护、权限边界保持、不按文件名合并授权）。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from support_agent.config import get_settings
from support_agent.db import (
    create_schema,
    verify_runtime_database_ready,
)
from support_agent.models import DocumentChunk, SourceDocument  # noqa: F401
from support_agent.services.cache import get_retrieval_cache
from support_agent.services.kb_rebuild import (
    StagedChunk,
    StagedDocument,
    apply_staged_kb_rebuild,
    prepare_staged_smartpv_documents,
)
from support_agent.services.semantic import get_embedding_backend

logger = logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="导入本地 SmartPV Markdown 知识库")
    parser.add_argument(
        "--source",
        type=Path,
        default=os.getenv("SMARTPV_KB_PATH"),
        help="包含 HCSA-SmartPV-V2.0-index.json 和知识库分卷目录的本地路径",
    )
    parser.add_argument(
        "--include-restricted",
        action="store_true",
        help="显式导入账号密码、密码重置等受限章节",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="按内容校验值原地重建明确输入的知识库索引"
        "（PostgreSQL 下须同时提供 --confirm-reset-kb-db 确认目标库名；"
        "保留其他已有文档、授权及历史引用，禁止按文件名合并授权）",
    )
    parser.add_argument(
        "--confirm-reset-kb-db",
        default=None,
        help="PostgreSQL 下配合 --reset 使用，必须与 DATABASE_URL 中的目标数据库名完全一致",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=None,
        help="每个检索片段的字符数，默认取配置 CHUNK_SIZE",
    )
    parser.add_argument(
        "--overlap",
        type=int,
        default=None,
        help="相邻片段的重叠字符数，默认取配置 CHUNK_OVERLAP",
    )
    return parser.parse_args()


async def _prepare_staged_documents(
    source: Path,
    *,
    include_restricted: bool,
    chunk_size: int,
    overlap: int,
    backend: Any,
    expected_dimension: int | None = None,
) -> list[StagedDocument]:
    dim = expected_dimension
    if dim is None:
        sig = str(getattr(backend, "signature", "") or "")
        if ":" in sig and sig.rsplit(":", 1)[1].isdigit():
            dim = int(sig.rsplit(":", 1)[1])
        else:
            dim = get_settings().vector_dimension
    return await prepare_staged_smartpv_documents(
        source,
        include_restricted=include_restricted,
        chunk_size=chunk_size,
        overlap=overlap,
        backend=backend,
        expected_dimension=dim,
    )


def _coerce_staged_documents(
    raw_items: list[Any],
    *,
    default_dimension: int,
) -> list[StagedDocument]:
    """Accept StagedDocument directly or legacy dict mocks in tests without losing validation."""
    out: list[StagedDocument] = []
    for item in raw_items:
        if isinstance(item, StagedDocument):
            out.append(item)
            continue
        pending = item.get("pending") or []
        vectors = item.get("vectors") or []
        if len(pending) != len(vectors):
            raise ValueError("EMBEDDING_COUNT_MISMATCH: 向量返回数量与片段数量不一致。")
        chunks = tuple(
            StagedChunk(
                position=pos,
                page=piece.page,
                content=piece.text,
                metadata=dict(meta),
                embedding=tuple(float(x) for x in vec),
            )
            for pos, ((meta, piece), vec) in enumerate(zip(pending, vectors, strict=True))
        )
        out.append(
            StagedDocument(
                filename=str(item["filename"]),
                checksum=str(item["checksum"]),
                sections_count=int(item.get("sections_count") or len(chunks)),
                chunks=chunks,
            )
        )
    _ = default_dimension
    return out


async def ingest_corpus_atomic(
    source: Path,
    *,
    reset: bool = False,
    confirm_reset_kb_db: str | None = None,
    include_restricted: bool = False,
    chunk_size: int | None = None,
    overlap: int | None = None,
    backend: Any | None = None,
    settings: Any | None = None,
) -> dict[str, int | bool | None]:
    """Safely ingest or identity-preservingly rebuild explicit corpus docs in one transaction."""
    from support_agent import db as db_mod

    cfg = settings or get_settings()
    eff_chunk = cfg.chunk_size if chunk_size is None else chunk_size
    eff_overlap = cfg.chunk_overlap if overlap is None else overlap
    if not 0 <= eff_overlap < eff_chunk:
        raise ValueError("overlap must be smaller than chunk_size")

    allow_legacy_create = await verify_runtime_database_ready(cfg)
    parsed = make_url(cfg.database_url)
    is_pg = (parsed.get_backend_name() or "").lower() == "postgresql"
    expected_pg_db = (parsed.database or "").strip() if is_pg else None

    if reset and is_pg:
        confirmed = (confirm_reset_kb_db or "").strip()
        if not confirmed or confirmed != expected_pg_db:
            raise SystemExit(
                "RESET_CONFIRMATION_REQUIRED: PostgreSQL 下 --reset 必须传入 "
                "--confirm-reset-kb-db 且与目标数据库名完全一致。"
            )

    emb_backend = backend or get_embedding_backend(cfg)

    # 阶段 A：先完成全部输入校验、读取、切块与向量计算；失败时零数据库写入或删除。
    raw_staged = await _prepare_staged_documents(
        source,
        include_restricted=include_restricted,
        chunk_size=eff_chunk,
        overlap=eff_overlap,
        backend=emb_backend,
        expected_dimension=cfg.vector_dimension,
    )
    staged = _coerce_staged_documents(raw_staged, default_dimension=cfg.vector_dimension)

    if allow_legacy_create:
        await create_schema()

    # 阶段 B：单写事务内原地更新，保留文档 ID、授权、未涉及文档与历史引用片段 ID。
    # 兼容直接 monkeypatch 本模块 SessionFactory 的调用方。
    session_factory = globals().get("SessionFactory") or db_mod.SessionFactory
    report = await apply_staged_kb_rebuild(
        session_factory,
        staged,
        reset=reset,
        is_pg=is_pg,
        expected_pg_db=expected_pg_db,
        embedding_signature=str(emb_backend.signature),
    )

    cache_invalidated: bool | None = None
    if report.documents_created or report.documents_updated:
        try:
            await get_retrieval_cache(cfg).invalidate()
            cache_invalidated = True
        except Exception:
            cache_invalidated = False
            logger.warning(
                "知识库索引已提交，但检索缓存失效失败；请检查缓存服务并手动触发缓存刷新。"
            )

    final_report = report.__class__(
        documents_created=report.documents_created,
        documents_updated=report.documents_updated,
        documents_skipped=report.documents_skipped,
        sections=report.sections,
        chunks_created=report.chunks_created,
        chunks_updated=report.chunks_updated,
        chunks_deleted=report.chunks_deleted,
        cache_invalidated=cache_invalidated,
    )
    return final_report.as_dict()


async def main() -> None:
    args = parse_args()
    if args.source is None:
        raise SystemExit("请使用 --source 指定本地知识库路径")

    settings = get_settings()
    chunk_size = args.chunk_size if args.chunk_size is not None else settings.chunk_size
    overlap = args.overlap if args.overlap is not None else settings.chunk_overlap
    backend = get_embedding_backend(settings)
    print(f"向量后端：{backend.signature}")
    print(f"切块参数：chunk_size={chunk_size} overlap={overlap}")

    report = await ingest_corpus_atomic(
        args.source,
        reset=args.reset,
        confirm_reset_kb_db=args.confirm_reset_kb_db,
        include_restricted=args.include_restricted,
        chunk_size=chunk_size,
        overlap=overlap,
        backend=backend,
        settings=settings,
    )
    cache_note = ""
    if report.get("cache_invalidated") is False:
        cache_note = "（注意：数据库已提交，但检索缓存失效失败，请检查缓存服务）"
    print(
        "导入完成："
        f"新增 {report['documents_created']}，"
        f"原地更新 {report['documents_updated']}，"
        f"跳过 {report['documents_skipped']}，"
        f"章节 {report['sections']}，"
        f"新增片段 {report['chunks_created']}，"
        f"更新片段 {report['chunks_updated']}，"
        f"移除片段 {report['chunks_deleted']}{cache_note}"
    )


if __name__ == "__main__":
    asyncio.run(main())
