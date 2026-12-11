"""Apply document grants before retrieval or reuse of prior knowledge answers."""

from fastapi import HTTPException
from sqlalchemy import or_, select

from ..models import DocumentAccessGrant, DocumentChunk, Message, UserAccount


def readable_chunk_clause(enabled: bool, reader: UserAccount | None):
    if not enabled or (reader is not None and reader.role == "admin"):
        return None
    public = DocumentChunk.chunk_metadata["visibility"].as_string() == "public"
    if reader is None:
        return public
    grants = select(DocumentAccessGrant.document_id).where(
        DocumentAccessGrant.user_id == reader.id
    )
    return or_(public, DocumentChunk.document_id.in_(grants))


async def require_readable_history(db, enabled: bool, reader: UserAccount | None, session_id: str):
    if readable_chunk_clause(enabled, reader) is None:
        return
    references = await db.scalars(
        select(Message.citations).where(
            Message.session_id == session_id, Message.role == "assistant"
        )
    )
    cited = [citation for citations in references for citation in (citations or ())]
    readable = await readable_citation_ids(db, enabled, reader, cited)
    if not citations_allowed(cited, readable):
        raise HTTPException(403, "这段会话的资料授权已变更，请新建会话。")


async def readable_citation_ids(db, enabled: bool, reader: UserAccount | None, citations):
    permission = readable_chunk_clause(enabled, reader)
    if permission is None:
        return None
    ids = {str(citation["chunk_id"]) for citation in citations if citation.get("chunk_id")}
    if not ids:
        return set()
    readable = await db.scalars(
        select(DocumentChunk.id).where(DocumentChunk.id.in_(ids), permission)
    )
    return {str(chunk_id) for chunk_id in readable}


def citations_allowed(citations, readable: set[str] | None) -> bool:
    return readable is None or all(
        str(citation.get("chunk_id")) in readable for citation in citations
    )
