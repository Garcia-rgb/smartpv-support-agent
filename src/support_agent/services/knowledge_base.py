from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .industry import build_chunk_metadata, extract_document_version

HEADING_PATTERN = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
STRONG_HEADING_PATTERN = re.compile(r"^\*\*(.+?)\*\*(?:\s+★+)?\s*$")
PAGE_RANGE_PATTERN = re.compile(r"p(\d+)[–-](\d+)")
RESTRICTED_SECTION_TERMS = ("账号、密码与默认值", "密码重置")
SMARTPV_CORPUS_ID = "smartpv_v2"


@dataclass(frozen=True)
class LoadedCorpusDocument:
    """Single-read frozen snapshot of one corpus markdown file plus its parsed sections."""

    document_id: str
    title: str
    source_path: Path
    filename: str
    raw_bytes: bytes
    checksum: str
    sections: tuple[KnowledgeChunk, ...]


@dataclass(frozen=True)
class KnowledgeChunk:
    """从一份知识库分卷中提取出的、带来源信息的章节。"""

    document_id: str
    document_title: str
    section_title: str
    page_start: int | None
    page_end: int | None
    source_path: Path
    content: str
    visibility: str = "local_only"
    restricted: bool = False
    # 这份分卷出自哪一版教材。标题和文件名里常常没有版本号（例如 M1 分卷），
    # 所以由导入侧从索引里读出来显式传入，避免版本冲突检测失去依据。
    document_version: str | None = None

    @property
    def metadata(self) -> dict[str, Any]:
        return build_chunk_metadata(
            document_id=self.document_id,
            document_title=self.document_title,
            section_title=self.section_title,
            source_file=self.source_path.name,
            corpus_id=SMARTPV_CORPUS_ID,
            content=self.content,
            extra={
                "page_start": self.page_start,
                "page_end": self.page_end,
                "visibility": self.visibility,
                "restricted": self.restricted,
            },
            document_version=self.document_version,
        )


def _parse_page_range(value: str | None) -> tuple[int | None, int | None]:
    match = PAGE_RANGE_PATTERN.search(value or "")
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def _standalone_heading(line: str) -> str | None:
    """识别 M9/M12 中用独立粗体表示、但没有使用 ## 的小节标题。"""
    match = STRONG_HEADING_PATTERN.match(line.strip())
    return match.group(1).strip() if match else None


def split_markdown_sections(text: str) -> list[tuple[str, str]]:
    """优先按 Markdown 二级标题切分，并兼容独立粗体小节标题。"""
    lines = text.splitlines()
    has_h2 = any(
        (match := HEADING_PATTERN.match(line)) and len(match.group(1)) == 2 for line in lines
    )
    document_title = "未命名章节"
    sections: list[tuple[str, list[str]]] = []
    current_title: str | None = None
    current_lines: list[str] = []

    def flush() -> None:
        nonlocal current_lines
        content = "\n".join(current_lines).strip()
        if current_title and content:
            sections.append((current_title, current_lines.copy()))
        current_lines = []

    for line in lines:
        heading = HEADING_PATTERN.match(line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip()
            if level == 1:
                document_title = title
                continue
            if level == 2:
                flush()
                current_title = title
                current_lines = [line]
                continue

        strong_title = _standalone_heading(line)
        if strong_title and not has_h2:
            flush()
            current_title = strong_title
            current_lines = [line]
            continue

        if current_title is not None:
            current_lines.append(line)

    flush()
    if not sections:
        body = "\n".join(lines[1:]).strip()
        return [(document_title, body)] if body else []
    return [(title, "\n".join(content).strip()) for title, content in sections]


def _load_index(index_path: Path) -> tuple[bytes, dict[str, Any]]:
    try:
        raw_index = index_path.read_bytes()
        index = json.loads(raw_index.decode("utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"知识库索引不存在：{index_path}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"知识库索引不是有效 JSON：{index_path}") from exc
    if not isinstance(index.get("modules"), list) or not isinstance(index.get("appendices"), list):
        raise ValueError("知识库索引缺少 modules 或 appendices")
    return raw_index, index


def load_smartpv_corpus_documents(
    root: Path,
    *,
    include_restricted: bool = False,
) -> list[LoadedCorpusDocument]:
    """Freeze index, volume listing & all volume bytes; verify whole batch after parsing."""
    root_resolved = root.resolve()
    index_path = root_resolved / "HCSA-SmartPV-V2.0-index.json"
    if index_path.is_symlink():
        raise ValueError("KB_SOURCE_UNSAFE: 知识库索引不得为符号链接。")
    raw_index, index = _load_index(index_path)
    split_dir_raw = root_resolved / "HCSA-SmartPV-V2.0-知识库分卷"
    if split_dir_raw.is_symlink():
        raise ValueError("KB_SOURCE_UNSAFE: 知识库分卷目录不得为符号链接。")
    split_dir = split_dir_raw.resolve()
    if not split_dir.is_dir() or not split_dir.is_relative_to(root_resolved):
        raise ValueError(f"知识库分卷目录不存在或越界：{split_dir}")

    # Snapshot ONLY the split directory entries (never scan unrelated directories).
    initial_split_entries = sorted(p.name for p in split_dir.iterdir())
    entries = [*index["modules"], *index["appendices"]]
    corpus_version = extract_document_version(
        str(index.get("source", "")), str(index.get("title", ""))
    )

    # Phase 1: freeze every input volume's raw bytes once before any parsing.
    frozen_volumes: list[tuple[dict[str, Any], str, str, Path, bytes, str]] = []
    for entry in entries:
        document_id = str(entry.get("id", "")).strip()
        title = str(entry.get("title", "")).strip()
        if not document_id or not title:
            raise ValueError("知识库索引存在缺少 id 或 title 的条目")

        file_prefix = document_id if document_id.startswith("M") else f"附录{document_id}"
        matches = sorted(split_dir.glob(f"{file_prefix}-*.md"))
        if len(matches) != 1:
            raise ValueError(f"{document_id} 应对应一份分卷，实际找到 {len(matches)} 份")
        source_path = matches[0]
        if source_path.is_symlink() or not source_path.resolve().is_relative_to(split_dir):
            raise ValueError(f"KB_SOURCE_UNSAFE: 分卷文件非法或越界：{source_path.name}")
        raw_bytes = source_path.read_bytes()
        doc_checksum = hashlib.sha256(raw_bytes).hexdigest()
        frozen_volumes.append((entry, document_id, title, source_path, raw_bytes, doc_checksum))

    # Phase 2: parse sections strictly from the frozen bytes (identical source as checksum).
    documents: list[LoadedCorpusDocument] = []
    for entry, document_id, title, source_path, raw_bytes, doc_checksum in frozen_volumes:
        page_start, page_end = _parse_page_range(entry.get("pages"))
        doc_sections: list[KnowledgeChunk] = []
        for section_title, content in split_markdown_sections(raw_bytes.decode("utf-8")):
            restricted = any(term in section_title for term in RESTRICTED_SECTION_TERMS)
            if restricted and not include_restricted:
                continue
            doc_sections.append(
                KnowledgeChunk(
                    document_id=document_id,
                    document_title=title,
                    section_title=section_title,
                    page_start=page_start,
                    page_end=page_end,
                    source_path=source_path,
                    content=content,
                    restricted=restricted,
                    document_version=corpus_version,
                )
            )
        if doc_sections:
            documents.append(
                LoadedCorpusDocument(
                    document_id=document_id,
                    title=title,
                    source_path=source_path,
                    filename=source_path.name,
                    raw_bytes=raw_bytes,
                    checksum=doc_checksum,
                    sections=tuple(doc_sections),
                )
            )

    # Phase 3: whole-batch final stability verification (index + directory listing + ALL volumes).
    if index_path.is_symlink() or not index_path.is_file() or index_path.read_bytes() != raw_index:
        raise ValueError("KB_SOURCE_UNSTABLE: 知识库索引在解析期间发生变化，已整批拒绝导入。")
    if split_dir_raw.is_symlink() or not split_dir.is_dir():
        raise ValueError("KB_SOURCE_UNSTABLE: 知识库分卷目录在解析期间发生变化，已整批拒绝导入。")
    if sorted(p.name for p in split_dir.iterdir()) != initial_split_entries:
        raise ValueError(
            "KB_SOURCE_UNSTABLE: 分卷目录文件集合发生变化（新增、删除或重命名），已整批拒绝导入。"
        )
    for _entry, _doc_id, _title, source_path, raw_bytes, _checksum in frozen_volumes:
        if (
            source_path.is_symlink()
            or not source_path.is_file()
            or not source_path.resolve().is_relative_to(split_dir)
            or source_path.read_bytes() != raw_bytes
        ):
            raise ValueError(
                f"KB_SOURCE_UNSTABLE: 分卷在整批解析期间发生变化（{source_path.name}），已拒导入。"
            )

    if not any(doc.sections for doc in documents):
        raise ValueError("知识库中没有可读取的章节")
    return documents


def load_smartpv_corpus(root: Path, *, include_restricted: bool = False) -> list[KnowledgeChunk]:
    """读取本地 SmartPV 分卷；默认排除账号密码等受限章节。"""
    docs = load_smartpv_corpus_documents(root, include_restricted=include_restricted)
    return [section for doc in docs for section in doc.sections]
