"""PG04-B2.2：SQLite 历史数据迁移与 PostgreSQL 独立恢复演练专项测试。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import traceback
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from support_agent.models import (
    AuditLog,
    Base,
    ConsumedConfirmationToken,
    Conversation,
    DocumentAccessGrant,
    DocumentChunk,
    EvaluationRun,
    Feedback,
    InputReceipt,
    LoginSession,
    Message,
    MessageImage,
    OamPackageArtifact,
    OamSessionContext,
    ReviewedCase,
    ServiceCase,
    SourceDocument,
    Ticket,
    UserAccount,
)
from support_agent.pg_restore_drill import PgDrillSession
from support_agent.services.auth import hash_password, token_hash, verify_password
from support_agent.sqlite_pg_migration import (
    MigrationDrillError,
    archive_kb_directory,
    canonicalize_dataset,
    create_backup_batch,
    create_sqlite_readonly_snapshot,
    migrate_dataset_to_pg,
    preflight_validate_sqlite_snapshot,
    prepare_migrated_empty_pg_db,
    restore_backup_batch,
    restore_kb_directory,
    scan_kb_directory,
    verify_backup_batch_integrity,
    verify_pg_against_expected,
    verify_rag_and_permissions,
)

FIXED_QUERIES = [
    "组串逆变器通信告警",
    "光伏组件温度检测",
    "储能电池电压采集",
]
SYNTHETIC_SIGNATURE = "synthetic-onnx-512"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _synthetic_vec_512(idx: int) -> list[float]:
    return [0.24680135 if pos == idx else 0.0002468 for pos in range(512)]


class _SyntheticOnnx512Backend:
    name = "onnx"
    signature = SYNTHETIC_SIGNATURE
    semantic_trust_floor = 1.0

    async def embed_async(self, items: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for text in items:
            matched = 0
            for idx, q in enumerate(FIXED_QUERIES):
                if q[:2] in text:
                    matched = idx
                    break
            out.append(_synthetic_vec_512(matched))
        return out


def _seed_synthetic_sqlite(db_path: Path) -> tuple[sa.Engine, dict[str, Any]]:
    """在临时目录构造未合并 WAL、无 alembic_version、覆盖全部 18 张表的合成旧 SQLite。"""
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    ts_shared = datetime(2026, 6, 15, 8, 30, 0, 123456)  # 故意使用无时区历史时间测试 UTC 约定
    ts_later = datetime(2026, 6, 15, 9, 45, 10, 654321, tzinfo=UTC)

    pw_auth = "SyntheticAuthUserPw_01!"
    pw_unauth = "SyntheticUnauthUserPw_02!"
    pw_admin = "SyntheticAdminUserPw_03!"

    users = [
        {
            "id": "usr-auth-01",
            "username": "pv-user-a",
            "password_hash": hash_password(pw_auth),
            "role": "user",
            "active": True,
            "created_at": ts_shared,
        },
        {
            "id": "usr-unauth-02",
            "username": "pv-user-b",
            "password_hash": hash_password(pw_unauth),
            "role": "user",
            "active": True,
            "created_at": ts_later,
        },
        {
            "id": "usr-admin-03",
            "username": "pv-admin",
            "password_hash": hash_password(pw_admin),
            "role": "admin",
            "active": True,
            "created_at": ts_later,
        },
    ]

    doc_public_bytes = "组串逆变器通信告警排查说明".encode()
    doc_private_bytes = "光伏组件温度检测与储能电池电压采集内部规范".encode()
    doc_disabled_bytes = "已停用历史测试资料不应被检索".encode()

    docs = [
        {
            "id": "doc-pub-01",
            "filename": "逆变器通信手册.txt",
            "content_type": "text/plain",
            "checksum": _sha256(doc_public_bytes),
            "created_at": ts_shared,
        },
        {
            "id": "doc-priv-02",
            "filename": "受限运维规范.md",
            "content_type": "text/markdown",
            "checksum": _sha256(doc_private_bytes),
            "created_at": ts_shared,
        },
        {
            "id": "doc-dis-03",
            "filename": "停用资料.txt",
            "content_type": "text/plain",
            "checksum": _sha256(doc_disabled_bytes),
            "created_at": ts_later,
        },
    ]

    chunks = [
        {
            "id": "chk-0",
            "document_id": "doc-pub-01",
            "position": 0,
            "page": 1,
            "content": FIXED_QUERIES[0],
            "metadata": {
                "visibility": "public",
                "enabled": True,
                "embedding_signature": SYNTHETIC_SIGNATURE,
            },
            "embedding": _synthetic_vec_512(0),
        },
        {
            "id": "chk-1",
            "document_id": "doc-priv-02",
            "position": 0,
            "page": 2,
            "content": FIXED_QUERIES[1],
            "metadata": {
                "visibility": "private",
                "enabled": True,
                "embedding_signature": SYNTHETIC_SIGNATURE,
            },
            "embedding": _synthetic_vec_512(1),
        },
        {
            "id": "chk-2",
            "document_id": "doc-priv-02",
            "position": 1,
            "page": None,
            "content": FIXED_QUERIES[2],
            "metadata": {
                "visibility": "private",
                "enabled": True,
                "embedding_signature": SYNTHETIC_SIGNATURE,
            },
            "embedding": _synthetic_vec_512(2),
        },
        {
            "id": "chk-dis",
            "document_id": "doc-dis-03",
            "position": 0,
            "page": 1,
            "content": "组串逆变器通信告警停用片段",
            "metadata": {
                "visibility": "public",
                "enabled": False,
                "embedding_signature": SYNTHETIC_SIGNATURE,
            },
            "embedding": _synthetic_vec_512(0),
        },
    ]

    img_bytes_0 = b"\x89PNG\r\n\x1a\n\x00\x01\x02synthetic-png-payload-0"
    img_bytes_1 = b"\xff\xd8\xff\xe0\x00\x10JFIF-synthetic-jpeg-1"
    oam_blob = b"\x1f\x8b\x08\x00synthetic-tar-gz-artifact"
    north_empty = b""  # 故意测试空字节 vs NULL

    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        Base.metadata.create_all(conn)

        for u in users:
            conn.execute(UserAccount.__table__.insert().values(**u))

        conn.execute(
            LoginSession.__table__.insert(),
            [
                {
                    "token_hash": token_hash("old-session-token-1"),
                    "user_id": "usr-auth-01",
                    "expires_at": 1900000000,
                    "created_at": ts_shared,
                },
                {
                    "token_hash": token_hash("old-session-token-2"),
                    "user_id": "usr-unauth-02",
                    "expires_at": 1900000000,
                    "created_at": ts_later,
                },
            ],
        )

        conn.execute(
            Conversation.__table__.insert(),
            [
                {"id": "conv-a-1", "user_id": "usr-auth-01", "created_at": ts_shared},
                {"id": "conv-a-2", "user_id": "usr-auth-01", "created_at": ts_later},
                {"id": "conv-b-1", "user_id": "usr-unauth-02", "created_at": ts_shared},
            ],
        )

        conn.execute(
            Message.__table__.insert(),
            [
                {
                    "id": "msg-a-1",
                    "session_id": "conv-a-1",
                    "role": "user",
                    "content": "请问组串逆变器通信告警怎么排查？",
                    "citations": [],
                    "created_at": ts_shared,
                },
                {
                    "id": "msg-a-2",
                    "session_id": "conv-a-1",
                    "role": "assistant",
                    "content": "请先检查 RS485 接线和通讯地址。",
                    "citations": [
                        {"chunk_id": "chk-0", "score": 0.91, "note": "第一条引用"},
                        {"chunk_id": "chk-1", "score": 0.72, "note": "第二条引用"},
                    ],
                    "created_at": ts_shared,  # 同会话同微秒时间戳样本
                },
                {
                    "id": "msg-b-1",
                    "session_id": "conv-b-1",
                    "role": "user",
                    "content": "储能电池温度异常怎么核实？",
                    "citations": [],
                    "created_at": ts_later,
                },
            ],
        )

        conn.execute(
            MessageImage.__table__.insert(),
            [
                {
                    "id": "img-0",
                    "message_id": "msg-a-1",
                    "position": 0,
                    "content_type": "image/png",
                    "data": img_bytes_0,
                },
                {
                    "id": "img-1",
                    "message_id": "msg-a-1",
                    "position": 1,
                    "content_type": "image/jpeg",
                    "data": img_bytes_1,
                },
            ],
        )

        for d in docs:
            conn.execute(SourceDocument.__table__.insert().values(**d))
        for ch in chunks:
            conn.execute(DocumentChunk.__table__.insert().values(**ch))
        conn.execute(
            DocumentAccessGrant.__table__.insert().values(
                document_id="doc-priv-02",
                user_id="usr-auth-01",
            )
        )

        conn.execute(
            InputReceipt.__table__.insert(),
            [
                {
                    "id": "rcpt-pending-1",
                    "fingerprint": "fp-pending-1",
                    "state": "started",
                    "result": {"step": "queued"},
                    "created_at": ts_shared,
                },
                {
                    "id": "rcpt-done-2",
                    "fingerprint": "fp-done-2",
                    "state": "done",
                    "result": {"reply": "ok", "order": [3, 1, 2]},
                    "created_at": ts_later,
                },
            ],
        )

        conn.execute(
            Ticket.__table__.insert().values(
                id="tkt-1",
                session_id="conv-a-1",
                device_sn="SN-PV-001",
                reason="RS485 周期性掉线",
                status="open",
                created_at=ts_shared,
            )
        )
        conn.execute(
            Feedback.__table__.insert().values(
                id="fb-1",
                message_id="msg-a-2",
                rating=5,
                comment="定位准确",
                created_at=ts_later,
            )
        )
        conn.execute(
            EvaluationRun.__table__.insert().values(
                id="eval-1",
                total=10,
                passed=9,
                score=0.9,
                details=[{"case": "T1", "ok": True}, {"case": "T2", "ok": False}],
                created_at=ts_later,
            )
        )
        conn.execute(
            AuditLog.__table__.insert().values(
                id="aud-1",
                actor="pv-admin",
                action="grant_access",
                resource="doc-priv-02",
                detail={"target_user": "usr-auth-01", "flags": ["r", "cite"]},
                created_at=ts_later,
            )
        )
        conn.execute(
            ConsumedConfirmationToken.__table__.insert().values(
                token_hash=token_hash("consumed-ticket-token-1"),
                user_id="usr-auth-01",
                ticket_id="tkt-1",
                created_at=ts_shared,
            )
        )
        conn.execute(
            ServiceCase.__table__.insert().values(
                id="case-1",
                user_id="usr-auth-01",
                session_id="conv-a-1",
                symptom="通信中断",
                device="SUN2000-100KTL",
                status="open",
                observations=["指示灯闪烁", "端口无应答"],
                answer="重插端子",
                citations=[{"chunk_id": "chk-0"}],
                cause="端子松动",
                solution="紧固端子",
                verification="通信恢复",
                revision=2,
                created_at=ts_shared,
            )
        )
        conn.execute(
            ReviewedCase.__table__.insert().values(
                id="rev-1",
                service_case_id="case-1",
                status="approved",
                reviewer="pv-admin",
                comment="同意归档",
                document_id="doc-pub-01",
                created_at=ts_later,
            )
        )
        conn.execute(
            OamPackageArtifact.__table__.insert().values(
                id="oam-art-1",
                session_id="conv-a-1",
                message_id="msg-a-2",
                user_id="usr-auth-01",
                filename="SmartLogger_Backup.tar.gz",
                size_bytes=len(oam_blob),
                summary={"devices": ["inv-1", "inv-2"], "version": "V300R023"},
                data=oam_blob,
                created_at=ts_later,
            )
        )
        conn.execute(
            OamSessionContext.__table__.insert().values(
                session_id="conv-a-1",
                user_id="usr-auth-01",
                base_backup_name="base.tar.gz",
                base_backup_data=oam_blob,
                north_name="empty-north.csv",
                north_data=north_empty,  # 区分空字节 b""
                south_models_blob=None,  # 区分 NULL
                last_plan={"steps": ["extract", "patch", "repack"]},
                updated_at=ts_later,
            )
        )

    meta = {
        "passwords": {"pv-user-a": pw_auth, "pv-user-b": pw_unauth, "pv-admin": pw_admin},
        "ts_shared_utc": "2026-06-15T08:30:00.123456+00:00",
        "img_sha256": _sha256(img_bytes_0),
        "oam_sha256": _sha256(oam_blob),
        "expected_table_counts": {
            "user_accounts": 3,
            "login_sessions": 0,
            "conversations": 3,
            "messages": 3,
            "message_images": 2,
            "source_documents": 3,
            "document_chunks": 4,
            "document_access_grants": 1,
            "input_receipts": 2,
            "tickets": 1,
            "feedback": 1,
            "evaluation_runs": 1,
            "audit_logs": 1,
            "consumed_confirmation_tokens": 1,
            "service_cases": 1,
            "reviewed_cases": 1,
            "oam_package_artifacts": 1,
            "oam_session_contexts": 1,
        },
        "sensitive_markers": [
            pw_auth,
            pw_unauth,
            pw_admin,
            "old-session-token-1",
            "consumed-ticket-token-1",
            "请问组串逆变器通信告警怎么排查？",
            "定位准确",
        ],
    }
    return engine, meta


def _seed_synthetic_kb_dir(kb_dir: Path) -> dict[str, dict[str, Any]]:
    """生成含中文文件名与嵌套目录的独立知识库（4 个文件，刻意与数据库 3 篇文档数不等）。"""
    (kb_dir / "逆变器" / "通信").mkdir(parents=True)
    (kb_dir / "储能" / "附件").mkdir(parents=True)
    (kb_dir / "逆变器" / "通信" / "组串告警.txt").write_text(
        "组串逆变器通信告警手册", encoding="utf-8"
    )
    (kb_dir / "逆变器" / "通信" / "接线图.bin").write_bytes(
        b"\x00\x01\x02" + "接线二进制".encode()
    )
    (kb_dir / "储能" / "温度规范.md").write_text("# 光伏组件与储能温度检测", encoding="utf-8")
    (kb_dir / "储能" / "附件" / "空文件.dat").write_bytes(b"")
    return scan_kb_directory(kb_dir)


def test_b2_2_preflight_blocks_invalid_sqlite_and_kb_mutations(tmp_path: Path) -> None:
    """写前预检与目录防护：缺表/多表/列漂移/孤儿/超长/坏JSON/重复编码/非法时间/错维/NaN/签名/KB防护。"""
    base_db = tmp_path / "base_source.db"
    writer, _ = _seed_synthetic_sqlite(base_db)
    writer.dispose()

    def _clone_and_mutate(tag: str, mutator) -> Path:
        copy_db = tmp_path / f"mut_{tag}.db"
        copy_db.write_bytes(base_db.read_bytes())
        conn = sqlite3.connect(str(copy_db))
        try:
            mutator(conn)
            conn.commit()
        finally:
            conn.close()
        return copy_db

    cases: list[tuple[str, Any, str]] = [
        ("missing_table", lambda c: c.execute("DROP TABLE reviewed_cases"), "SOURCE_MISSING_TABLE"),
        (
            "extra_table",
            lambda c: c.execute("CREATE TABLE legacy_extra (id TEXT PRIMARY KEY)"),
            "SOURCE_EXTRA_TABLE",
        ),
        (
            "extra_col",
            lambda c: c.execute("ALTER TABLE tickets ADD COLUMN extra_col TEXT"),
            "SOURCE_EXTRA_COLUMN",
        ),
        (
            "missing_col",
            lambda c: (
                c.execute("PRAGMA foreign_keys=OFF"),
                c.execute("DROP TABLE feedback"),
                c.execute(
                    "CREATE TABLE feedback (id TEXT PRIMARY KEY, message_id TEXT NOT NULL, "
                    "rating INTEGER NOT NULL, created_at DATETIME NOT NULL)"
                ),
            ),
            "SOURCE_MISSING_COLUMN",
        ),
        (
            "orphan_fk",
            lambda c: (
                c.execute("PRAGMA foreign_keys=OFF"),
                c.execute(
                    "INSERT INTO tickets (id, session_id, device_sn, reason, status, created_at) "
                    "VALUES ('tkt-orphan', 'non-existent-conv', NULL, 'bad', 'open', "
                    "'2026-06-15 08:30:00')"
                ),
            ),
            "SOURCE_ORPHAN_FOREIGN_KEY",
        ),
        (
            "too_long",
            lambda c: c.execute("UPDATE user_accounts SET role = ?", ("x" * 20,)),
            "SOURCE_VALUE_TOO_LONG",
        ),
        (
            "bad_json",
            lambda c: c.execute("UPDATE messages SET citations = '{bad-json' WHERE id='msg-a-1'"),
            "SOURCE_INVALID_JSON",
        ),
        (
            "double_encoded_json",
            lambda c: c.execute(
                "UPDATE audit_logs SET detail = ?", (json.dumps(json.dumps({"k": 1})),)
            ),
            "SOURCE_INVALID_JSON",
        ),
        (
            "bad_datetime",
            lambda c: c.execute("UPDATE conversations SET created_at = 'not-a-date'"),
            "SOURCE_INVALID_DATETIME",
        ),
        (
            "wrong_dim",
            lambda c: c.execute(
                "UPDATE document_chunks SET embedding = ? WHERE id='chk-0'",
                (json.dumps([0.1] * 384),),
            ),
            "SOURCE_VECTOR_DIMENSION_MISMATCH",
        ),
        (
            "nan_vector",
            lambda c: c.execute(
                "UPDATE document_chunks SET embedding = ? WHERE id='chk-0'",
                (json.dumps([float("nan")] + [0.1] * 511, allow_nan=True),),
            ),
            "SOURCE_VECTOR_INVALID_VALUE",
        ),
        (
            "wrong_sig",
            lambda c: c.execute(
                "UPDATE document_chunks SET metadata = ? WHERE id='chk-0'",
                (json.dumps({"visibility": "public", "embedding_signature": "hash-384"}),),
            ),
            "SOURCE_EMBEDDING_SIGNATURE_MISMATCH",
        ),
        (
            "unique_violation",
            lambda c: (
                c.execute("DROP INDEX ix_user_accounts_username"),
                c.execute(
                    "INSERT INTO user_accounts "
                    "(id, username, password_hash, role, active, created_at) "
                    "VALUES ('usr-dup', 'pv-user-a', 'hash', 'user', 1, '2026-06-15 08:30:00')"
                ),
            ),
            "SOURCE_UNIQUE_VIOLATION",
        ),
    ]

    for tag, mutator, expected_code in cases:
        bad_db = _clone_and_mutate(tag, mutator)
        snap_path = tmp_path / f"snap_{tag}.db"
        if tag == "orphan_fk":
            with pytest.raises(MigrationDrillError) as exc:
                create_sqlite_readonly_snapshot(bad_db, snap_path)
            assert exc.value.code == expected_code
        else:
            snap = create_sqlite_readonly_snapshot(bad_db, snap_path)
            with pytest.raises(MigrationDrillError) as exc:
                preflight_validate_sqlite_snapshot(
                    snap.snapshot_path,
                    expected_dimension=512,
                    expected_signature=SYNTHETIC_SIGNATURE,
                )
            assert exc.value.code == expected_code, f"{tag} got {exc.value.code}"

    # 知识库目录变化与混入备份产物拦截
    kb_dir = tmp_path / "kb_src"
    kb_manifest = _seed_synthetic_kb_dir(kb_dir)
    (kb_dir / "逆变器" / "通信" / "组串告警.txt").write_text("已被改动", encoding="utf-8")
    with pytest.raises(MigrationDrillError) as exc_mut:
        archive_kb_directory(kb_dir, tmp_path / "kb_mut.zip", kb_manifest)
    assert exc_mut.value.code == "KB_DIRECTORY_MUTATED"

    bad_kb_dir = tmp_path / "kb_with_backup"
    _seed_synthetic_kb_dir(bad_kb_dir)
    (bad_kb_dir / "backups").mkdir()
    with pytest.raises(MigrationDrillError) as exc_bak:
        scan_kb_directory(bad_kb_dir)
    assert exc_bak.value.code == "KB_BACKUP_DIR_MIXED"

    # ZIP 路径穿越拦截
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "evil")
    with pytest.raises(MigrationDrillError) as exc_zip:
        restore_kb_directory(
            evil_zip,
            _sha256(evil_zip.read_bytes()),
            {"../escape.txt": {"size": 4, "sha256": _sha256(b"evil")}},
            tmp_path / "evil_out",
        )
    assert exc_zip.value.code == "KB_ARCHIVE_PATH_TRAVERSAL"


def test_b2_2_end_to_end_migration_rollback_two_batch_restore_and_tamper_detection(
    tmp_path: Path,
) -> None:
    """端到端演练：只读快照、中断回滚、18表对账、权限检索、两批备份恢复及等数量篡改检测。"""
    source_db = tmp_path / "legacy_desktop.db"
    kb_dir = tmp_path / "legacy_kb"
    kb_manifest_1 = _seed_synthetic_kb_dir(kb_dir)
    assert len(kb_manifest_1) == 4

    writer_engine, meta = _seed_synthetic_sqlite(source_db)
    assert Path(f"{source_db}-wal").exists()

    snap_path = tmp_path / "isolated_snapshot.db"
    snap = create_sqlite_readonly_snapshot(source_db, snap_path)
    assert snap.wal_present is True
    assert snap.integrity_ok is True
    assert snap.foreign_key_ok is True

    # 释放写入引擎后锁定源库指纹，确保到演练结束源库字节与无 alembic_version 状态不变
    writer_engine.dispose()
    source_fingerprint_closed = _sha256(source_db.read_bytes())

    dataset = preflight_validate_sqlite_snapshot(
        snap.snapshot_path,
        expected_dimension=512,
        expected_signature=SYNTHETIC_SIGNATURE,
    )
    assert dataset.expected_row_counts == meta["expected_table_counts"]
    assert dataset.revoked_login_session_count == 2
    assert len(dataset.table_names) == 18

    # 独立固定预期校验（验证无时区时间按 UTC 转换、NULL 与空字节区分）
    expected_canonical = canonicalize_dataset(dataset.tables_rows, expected_dimension=512)
    assert expected_canonical["messages"][0]["created_at"] == meta["ts_shared_utc"]
    oam_ctx_row = expected_canonical["oam_session_contexts"][0]
    assert oam_ctx_row["north_data"] == {"null": False, "len": 0, "sha256": _sha256(b"")}
    assert oam_ctx_row["south_models_blob"] == {"null": True}
    assert expected_canonical["message_images"][0]["data"]["sha256"] == meta["img_sha256"]
    assert expected_canonical["oam_package_artifacts"][0]["data"]["sha256"] == meta["oam_sha256"]

    # SQLite 快照上先测一次 RAG 基准，供 PG 迁移库与恢复库对比
    backend = _SyntheticOnnx512Backend()
    snap_rag = asyncio.run(
        verify_rag_and_permissions(
            f"sqlite+aiosqlite:///file:{snap_path.resolve().as_posix()}?mode=ro&uri=true",
            backend=backend,
            queries=FIXED_QUERIES,
            authorized_user_id="usr-auth-01",
            unauthorized_user_id="usr-unauth-02",
            restricted_doc_id="doc-priv-02",
            disabled_chunk_id="chk-dis",
        )
    )
    assert snap_rag["authorized_sees_restricted_doc"] is True
    assert snap_rag["unauthorized_sees_restricted_doc"] is False
    assert snap_rag["disabled_chunk_visible"] is False
    assert len(snap_rag["top2_by_query"]) == 3
    assert all(len(hits) == 2 for hits in snap_rag["top2_by_query"])
    assert [hits[0] for hits in snap_rag["top2_by_query"]] == ["chk-0", "chk-1", "chk-2"]

    work_dir = tmp_path / "pg_drill_work"
    session = PgDrillSession(work_dir=work_dir)
    with session:
        async def _run_pg_drill() -> None:
            # 1. 创建目标迁移空库并执行 0001（512 维）
            mig_db = session.source_db
            mig_url = prepare_migrated_empty_pg_db(
                session, mig_db, embedding_backend="onnx", embedding_dimension=512
            )

            # 2. 先验证 384 维错误目标库被写前拦截
            wrong_dim_db = f"smartpv_dim384_{session.run_id[:8]}"
            session.register_target_database(wrong_dim_db)
            session.create_empty_database(wrong_dim_db)
            prepare_migrated_empty_pg_db(
                session, wrong_dim_db, embedding_backend="hash", embedding_dimension=384
            )
            with pytest.raises(MigrationDrillError) as exc_dim:
                await migrate_dataset_to_pg(session, wrong_dim_db, dataset)
            assert exc_dim.value.code == "TARGET_VECTOR_DIMENSION_MISMATCH"

            # 3. 写入父子表 messages 后注入中断，验证单事务完整回滚（18 表全为 0 行）
            with pytest.raises(MigrationDrillError) as exc_int:
                await migrate_dataset_to_pg(
                    session, mig_db, dataset, batch_size=1, fault_after_table="messages"
                )
            assert exc_int.value.code == "MIGRATION_INTERRUPTED"
            empty_counts = {
                t.name: int(session._scalar_sql(mig_db, f'SELECT COUNT(*) FROM "{t.name}";'))
                for t in Base.metadata.sorted_tables
            }
            assert all(cnt == 0 for cnt in empty_counts.values())

            # 4. 重试成功迁移并独立对账 18 表；重跑同目标被拒绝
            mig_summary = await migrate_dataset_to_pg(session, mig_db, dataset, batch_size=2)
            assert mig_summary["ok"] is True
            assert len(mig_summary["checkpoints"]) == 18
            reconcile_mig = await verify_pg_against_expected(
                mig_url, expected_canonical, expected_dimension=512
            )
            assert reconcile_mig["ok"] is True
            assert reconcile_mig["table_counts"] == meta["expected_table_counts"]

            with pytest.raises(MigrationDrillError) as exc_repeat:
                await migrate_dataset_to_pg(session, mig_db, dataset)
            assert exc_repeat.value.code == "TARGET_NOT_EMPTY"
            assert (
                await verify_pg_against_expected(
                    mig_url, expected_canonical, expected_dimension=512
                )
            )["ok"] is True

            # 5. 验证登录态撤销与密码复用、未决输入不重放、令牌防重放、RAG 与权限一致性
            mig_eng = create_async_engine(mig_url)
            mig_factory = async_sessionmaker(mig_eng, expire_on_commit=False)
            try:
                async with mig_factory() as db_sess:
                    assert (
                        await db_sess.get(LoginSession, token_hash("old-session-token-1"))
                    ) is None
                    u_a = await db_sess.get(UserAccount, "usr-auth-01")
                    assert u_a is not None
                    assert verify_password(meta["passwords"]["pv-user-a"], u_a.password_hash)
                    rcpt = await db_sess.get(InputReceipt, "rcpt-pending-1")
                    assert rcpt is not None and rcpt.state == "started"

                    db_sess.add(
                        ConsumedConfirmationToken(
                            token_hash=token_hash("consumed-ticket-token-1"),
                            user_id="usr-auth-01",
                            ticket_id="tkt-1",
                        )
                    )
                    with pytest.raises(IntegrityError):
                        await db_sess.commit()
                    await db_sess.rollback()
            finally:
                await mig_eng.dispose()

            pg_rag = await verify_rag_and_permissions(
                mig_url,
                backend=backend,
                queries=FIXED_QUERIES,
                authorized_user_id="usr-auth-01",
                unauthorized_user_id="usr-unauth-02",
                restricted_doc_id="doc-priv-02",
                disabled_chunk_id="chk-dis",
            )
            assert pg_rag == snap_rag

            # 6. 生成第一批原生备份 batch-01 并恢复到独立 template0 空库 + 新知识库目录
            batch1_dir = tmp_path / "backups" / "batch-01"
            manifest1 = create_backup_batch(
                session,
                mig_db,
                kb_dir,
                kb_manifest_1,
                batch1_dir,
                batch_id="batch-01",
            )
            assert manifest1["kb_file_count"] == 4

            # 写前拒绝：维度错配、非空库
            with pytest.raises(MigrationDrillError) as exc_bdim:
                verify_backup_batch_integrity(
                    batch1_dir,
                    expected_batch_id="batch-01",
                    expected_manifest_sha256=manifest1["manifest_sha256"],
                    expected_dimension=384,
                )
            assert exc_bdim.value.code == "BATCH_METADATA_MISMATCH"
            with pytest.raises(MigrationDrillError) as exc_nonempty:
                session.register_target_database(mig_db)
                await restore_backup_batch(
                    session,
                    batch1_dir,
                    mig_db,
                    tmp_path / "kb_unused",
                    expected_batch_id="batch-01",
                    expected_manifest_sha256=manifest1["manifest_sha256"],
                )
            assert exc_nonempty.value.code == "RESTORE_TARGET_NOT_EMPTY"

            # 正向恢复到干净 template0 空库
            rst1_kb_dir = tmp_path / "restored_kb_1"
            rst1_res = await restore_backup_batch(
                session,
                batch1_dir,
                session.restore_db,
                rst1_kb_dir,
                expected_batch_id="batch-01",
                expected_manifest_sha256=manifest1["manifest_sha256"],
            )
            assert rst1_res["ok"] is True
            assert rst1_res["table_count"] == 18
            assert rst1_res["db_table_counts"] == meta["expected_table_counts"]
            rst1_url = session.db_url(session.restore_db)
            assert (
                await verify_pg_against_expected(
                    rst1_url, expected_canonical, expected_dimension=512
                )
            )["ok"] is True
            rst1_rag = await verify_rag_and_permissions(
                rst1_url,
                backend=backend,
                queries=FIXED_QUERIES,
                authorized_user_id="usr-auth-01",
                unauthorized_user_id="usr-unauth-02",
                restricted_doc_id="doc-priv-02",
                disabled_chunk_id="chk-dis",
            )
            assert rst1_rag == snap_rag

            # 7. 测试侧构造截断归档恢复到另一 template0 空库 -> 失败且 public 表数为 0
            trunc_batch_dir = tmp_path / "backups" / "batch-01-trunc"
            trunc_batch_dir.mkdir(parents=True)
            raw_dump = (batch1_dir / "database.dump").read_bytes()
            trunc_dump = raw_dump[: len(raw_dump) // 2]
            (trunc_batch_dir / "database.dump").write_bytes(trunc_dump)
            (trunc_batch_dir / "kb_files.zip").write_bytes(
                (batch1_dir / "kb_files.zip").read_bytes()
            )
            trunc_manifest = json.loads((batch1_dir / "batch_manifest.json").read_text("utf-8"))
            trunc_manifest["pg_dump_bytes"] = len(trunc_dump)
            trunc_manifest["pg_dump_sha256"] = _sha256(trunc_dump)
            trunc_manifest_bytes = json.dumps(
                trunc_manifest, ensure_ascii=False, indent=2, sort_keys=True
            ).encode("utf-8")
            (trunc_batch_dir / "batch_manifest.json").write_bytes(trunc_manifest_bytes)
            with pytest.raises(MigrationDrillError) as exc_trunc:
                await restore_backup_batch(
                    session,
                    trunc_batch_dir,
                    session.fault_db,
                    tmp_path / "kb_fault_unused",
                    expected_batch_id="batch-01",
                    expected_manifest_sha256=_sha256(trunc_manifest_bytes),
                )
            assert exc_trunc.value.code == "PG_RESTORE_FAILED"
            assert "public_tables=0" in str(exc_trunc.value)

            # 8. 等数量篡改反例（只作用于恢复库和恢复目录，验证迁移库与源目录不变）
            def _exec_restore_sql(sql: str) -> None:
                res = session.exec_pg_tool(
                    [
                        "psql",
                        "-U",
                        session.user,
                        "-d",
                        session.restore_db,
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-c",
                        sql,
                    ]
                )
                assert res.returncode == 0, res.stderr

            # 8a. 附件首字节篡改 -> 仅命中 message_images + BINARY_HASH_MISMATCH
            _exec_restore_sql(
                "UPDATE message_images SET data = set_byte(data, 0, 1) WHERE id = 'img-0';"
            )
            diff_img = await verify_pg_against_expected(
                rst1_url, expected_canonical, expected_dimension=512
            )
            assert diff_img["ok"] is False
            assert diff_img["mismatched_tables"] == ["message_images"]
            assert diff_img["error_categories"] == ["BINARY_HASH_MISMATCH"]

            # 8b. 归属篡改 -> 命中 conversations + OWNERSHIP_MISMATCH
            _exec_restore_sql(
                "UPDATE conversations SET user_id = 'usr-unauth-02' WHERE id = 'conv-a-1';"
            )
            diff_own = await verify_pg_against_expected(
                rst1_url, expected_canonical, expected_dimension=512
            )
            assert "conversations" in diff_own["mismatched_tables"]
            assert "OWNERSHIP_MISMATCH" in diff_own["error_categories"]

            # 8c. 消息正文篡改 -> 命中 messages + DATA_MISMATCH
            _exec_restore_sql(
                "UPDATE messages SET content = '被篡改的正文' WHERE id = 'msg-a-1';"
            )
            diff_msg = await verify_pg_against_expected(
                rst1_url, expected_canonical, expected_dimension=512
            )
            assert "messages" in diff_msg["mismatched_tables"]
            assert "DATA_MISMATCH" in diff_msg["error_categories"]

            # 8d. 恢复目录同名同长度单字节篡改 -> 被 KB_RESTORE_MISMATCH 检出
            target_kb_file = rst1_kb_dir / "逆变器" / "通信" / "接线图.bin"
            orig_kb_bytes = target_kb_file.read_bytes()
            target_kb_file.write_bytes(b"X" + orig_kb_bytes[1:])
            assert len(target_kb_file.read_bytes()) == len(orig_kb_bytes)
            assert scan_kb_directory(rst1_kb_dir) != kb_manifest_1

            # 核实迁移库、源知识库目录与源 SQLite 均毫发无损
            assert (
                await verify_pg_against_expected(
                    mig_url, expected_canonical, expected_dimension=512
                )
            )["ok"] is True
            assert scan_kb_directory(kb_dir) == kb_manifest_1

            # 9. 迁移后向 PG 写入第二批业务增量并在知识库新增文件 -> 第二批备份 batch-02 恢复
            mig_eng2 = create_async_engine(mig_url)
            mig_factory2 = async_sessionmaker(mig_eng2, expire_on_commit=False)
            ts_batch2 = datetime(2026, 6, 16, 14, 0, 0, 987654, tzinfo=UTC)
            try:
                async with mig_factory2() as s2:
                    s2.add(
                        Conversation(
                            id="conv-batch2-1",
                            user_id="usr-auth-01",
                            created_at=ts_batch2,
                        )
                    )
                    s2.add(
                        SourceDocument(
                            id="doc-batch2-4",
                            filename="第二批新增手册.txt",
                            content_type="text/plain",
                            checksum=_sha256("夜间储能待机检查指引".encode()),
                            created_at=ts_batch2,
                        )
                    )
                    await s2.flush()
                    s2.add(
                        Message(
                            id="msg-batch2-1",
                            session_id="conv-batch2-1",
                            role="user",
                            content="迁移后第二批新增问题：夜间储能待机检查",
                            citations=[{"chunk_id": "chk-2", "score": 0.88}],
                            created_at=ts_batch2,
                        )
                    )
                    s2.add(
                        DocumentChunk(
                            id="chk-batch2-4",
                            document_id="doc-batch2-4",
                            position=0,
                            page=1,
                            content="夜间储能待机检查指引",
                            chunk_metadata={
                                "visibility": "public",
                                "enabled": True,
                                "embedding_signature": SYNTHETIC_SIGNATURE,
                            },
                            embedding=_synthetic_vec_512(2),
                        )
                    )
                    await s2.commit()
            finally:
                await mig_eng2.dispose()

            (kb_dir / "储能" / "第二批新增指引.txt").write_text(
                "迁移后第二批新增知识文件", encoding="utf-8"
            )
            kb_manifest_2 = scan_kb_directory(kb_dir)
            assert len(kb_manifest_2) == 5

            batch2_dir = tmp_path / "backups" / "batch-02"
            manifest2 = create_backup_batch(
                session,
                mig_db,
                kb_dir,
                kb_manifest_2,
                batch2_dir,
                batch_id="batch-02",
            )
            assert manifest2["db_table_counts"]["messages"] == 4
            assert manifest2["db_table_counts"]["source_documents"] == 4
            assert manifest2["kb_file_count"] == 5

            rst2_db = f"smartpv_rst2_{session.run_id[:8]}"
            session.register_target_database(rst2_db)
            session.create_empty_database(rst2_db)
            rst2_kb_dir = tmp_path / "restored_kb_2"
            rst2_res = await restore_backup_batch(
                session,
                batch2_dir,
                rst2_db,
                rst2_kb_dir,
                expected_batch_id="batch-02",
                expected_manifest_sha256=manifest2["manifest_sha256"],
            )
            assert rst2_res["ok"] is True
            assert rst2_res["kb_file_count"] == 5

            from support_agent.sqlite_pg_migration import read_pg_canonical_dataset

            mig_canon_2 = await read_pg_canonical_dataset(mig_url, expected_dimension=512)
            rst2_check = await verify_pg_against_expected(
                session.db_url(rst2_db), mig_canon_2, expected_dimension=512
            )
            assert rst2_check["ok"] is True
            assert rst2_check["table_counts"]["messages"] == 4
            assert rst2_check["table_counts"]["document_chunks"] == 5

            # 复核第一批备份清单仍独立有效
            recheck_batch1 = verify_backup_batch_integrity(
                batch1_dir,
                expected_batch_id="batch-01",
                expected_manifest_sha256=manifest1["manifest_sha256"],
            )
            assert recheck_batch1["batch_id"] == "batch-01"

            # 10. 确认演练错误消息与敏感信息隔离（不泄露密码、令牌或行原文）
            for err_obj in (exc_int.value, exc_repeat.value, exc_trunc.value):
                msg_text = str(err_obj)
                for secret in meta["sensitive_markers"]:
                    assert secret not in msg_text
                assert session.password not in msg_text
                assert "postgresql+asyncpg://" not in msg_text

        asyncio.run(_run_pg_drill())

    # 11. 退出上下文后验证隔离容器、卷与临时工作目录已彻底清理，源库指纹未变
    assert session.container_status == "cleaned"
    assert session.volume_status == "cleaned"
    assert session.temp_dir_status == "cleaned"
    assert _sha256(source_db.read_bytes()) == source_fingerprint_closed
    ro_check = sqlite3.connect(f"file:{source_db.resolve().as_posix()}?mode=ro", uri=True)
    try:
        assert (
            ro_check.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'"
            ).fetchone()
            is None
        )
    finally:
        ro_check.close()


def test_b2_2_r1_blocker1_kb_target_nonempty_must_preserve_empty_db_and_retry(
    tmp_path: Path,
) -> None:
    """R1 阻断 1 红灯：KB 恢复目标非空时，数据库不得先提交 19 张表，且同库换空目录可重试。"""
    source_db = tmp_path / "r1_b1_src.db"
    kb_dir = tmp_path / "r1_b1_kb"
    kb_manifest = _seed_synthetic_kb_dir(kb_dir)
    writer, _ = _seed_synthetic_sqlite(source_db)
    writer.dispose()

    snap = create_sqlite_readonly_snapshot(source_db, tmp_path / "r1_b1_snap.db")
    dataset = preflight_validate_sqlite_snapshot(
        snap.snapshot_path, expected_dimension=512, expected_signature=SYNTHETIC_SIGNATURE
    )
    expected_canonical = canonicalize_dataset(dataset.tables_rows, expected_dimension=512)

    session = PgDrillSession(work_dir=tmp_path / "r1_b1_pg")
    with session:
        async def _drill() -> None:
            mig_db = session.source_db
            prepare_migrated_empty_pg_db(
                session, mig_db, embedding_backend="onnx", embedding_dimension=512
            )
            await migrate_dataset_to_pg(session, mig_db, dataset)

            batch_dir = tmp_path / "r1_b1_batch1"
            manifest = create_backup_batch(
                session, mig_db, kb_dir, kb_manifest, batch_dir, batch_id="r1-batch-01"
            )

            occupied_kb = tmp_path / "r1_b1_occupied_kb"
            occupied_kb.mkdir()
            (occupied_kb / "keep.txt").write_bytes(b"keep-original")

            kwargs: dict[str, Any] = {}
            if "manifest_sha256" in manifest:
                kwargs["expected_batch_id"] = "r1-batch-01"
                kwargs["expected_manifest_sha256"] = manifest["manifest_sha256"]

            with pytest.raises(MigrationDrillError) as exc_kb:
                await restore_backup_batch(
                    session, batch_dir, session.restore_db, occupied_kb, **kwargs
                )
            assert exc_kb.value.code == "KB_RESTORE_TARGET_NOT_EMPTY"
            assert (occupied_kb / "keep.txt").read_bytes() == b"keep-original"
            public_tables = int(
                session._scalar_sql(
                    session.restore_db,
                    "SELECT COUNT(*) FROM pg_tables WHERE schemaname = 'public';",
                )
            )
            assert public_tables == 0, f"恢复失败后目标库竟已提交 {public_tables} 张表"
            assert (
                session._collect_database_user_objects(session.restore_db)
                == session._template0_baseline
            )

            # 同库换空目录重试应成功
            clean_kb = tmp_path / "r1_b1_clean_kb"
            rst_res = await restore_backup_batch(
                session, batch_dir, session.restore_db, clean_kb, **kwargs
            )
            assert rst_res["ok"] is True
            assert (
                await verify_pg_against_expected(
                    session.db_url(session.restore_db),
                    expected_canonical,
                    expected_dimension=512,
                )
            )["ok"] is True

            # 晚期校验/发布失败 -> 禁止发布半成品目录，废弃目标库被隔离，新空库可重试成功
            quarantine_db = f"smartpv_qdb_{session.run_id[:8]}"
            session.register_target_database(quarantine_db)
            session.create_empty_database(quarantine_db)
            late_kb_dir = tmp_path / "r1_b1_late_kb"

            def _fail_before_publish() -> None:
                raise MigrationDrillError("LATE_PUBLISH_ABORT", "restore_verify", "模拟晚期失败")

            with pytest.raises(MigrationDrillError) as exc_late:
                await restore_backup_batch(
                    session,
                    batch_dir,
                    quarantine_db,
                    late_kb_dir,
                    on_before_publish=_fail_before_publish,
                    **kwargs,
                )
            assert exc_late.value.code == "LATE_PUBLISH_ABORT"
            assert not late_kb_dir.exists()
            with pytest.raises(MigrationDrillError) as exc_reuse:
                await restore_backup_batch(session, batch_dir, quarantine_db, late_kb_dir, **kwargs)
            assert exc_reuse.value.code == "RESTORE_TARGET_QUARANTINED"

            retry_new_db = f"smartpv_retry_{session.run_id[:8]}"
            session.register_target_database(retry_new_db)
            session.create_empty_database(retry_new_db)
            rst_retry = await restore_backup_batch(
                session, batch_dir, retry_new_db, late_kb_dir, **kwargs
            )
            assert rst_retry["ok"] is True
            assert rst_retry["table_count"] == 18

            # 晚期失败叠加清理自身失败 -> 报 RESTORE_CLEANUP_UNVERIFIED 且保留 original_error
            cleanup_fail_db = f"smartpv_cfail_{session.run_id[:8]}"
            session.register_target_database(cleanup_fail_db)
            session.create_empty_database(cleanup_fail_db)
            orig_drop = session.drop_database_if_managed

            def _broken_drop(_db_name: str) -> None:
                raise RuntimeError("drop failed")

            session.drop_database_if_managed = _broken_drop  # type: ignore[method-assign]
            try:
                with pytest.raises(MigrationDrillError) as exc_cf:
                    await restore_backup_batch(
                        session,
                        batch_dir,
                        cleanup_fail_db,
                        tmp_path / "r1_b1_cfail_kb",
                        on_before_publish=_fail_before_publish,
                        **kwargs,
                    )
                assert exc_cf.value.code == "RESTORE_CLEANUP_UNVERIFIED"
                assert isinstance(exc_cf.value.original_error, MigrationDrillError)
                assert exc_cf.value.original_error.code == "LATE_PUBLISH_ABORT"
            finally:
                session.drop_database_if_managed = orig_drop  # type: ignore[method-assign]
                session.managed_restore_targets.add(cleanup_fail_db)
                orig_drop(cleanup_fail_db)
                session.managed_restore_targets.discard(cleanup_fail_db)

        asyncio.run(_drill())


def test_b2_2_r1_blocker2_batch_manifest_tamper_swap_and_duplicate_dir_rejected(
    tmp_path: Path,
) -> None:
    """R1 阻断 2：批次号/版本/行数篡改、异批替换、交换归档、重复目录及未登记源库均写前拒绝。"""
    source_db = tmp_path / "r1_b2_src.db"
    kb_dir = tmp_path / "r1_b2_kb"
    kb_manifest = _seed_synthetic_kb_dir(kb_dir)
    writer, _ = _seed_synthetic_sqlite(source_db)
    writer.dispose()

    snap = create_sqlite_readonly_snapshot(source_db, tmp_path / "r1_b2_snap.db")
    dataset = preflight_validate_sqlite_snapshot(
        snap.snapshot_path, expected_dimension=512, expected_signature=SYNTHETIC_SIGNATURE
    )

    session = PgDrillSession(work_dir=tmp_path / "r1_b2_pg")
    with session:
        async def _drill() -> None:
            mig_db = session.source_db
            prepare_migrated_empty_pg_db(
                session, mig_db, embedding_backend="onnx", embedding_dimension=512
            )
            await migrate_dataset_to_pg(session, mig_db, dataset)

            batch1 = tmp_path / "r1_b2_batch1"
            m1 = create_backup_batch(
                session, mig_db, kb_dir, kb_manifest, batch1, batch_id="b2-batch-01"
            )
            sha1 = m1["manifest_sha256"]

            # 1. 未登记来源库拒绝备份；重复写同一目录拒绝且前批摘要不变
            with pytest.raises(MigrationDrillError) as exc_unmanaged:
                create_backup_batch(
                    session, "unmanaged_external_db", kb_dir, kb_manifest, tmp_path / "b_unm",
                    batch_id="unm",
                )
            assert exc_unmanaged.value.code == "BACKUP_SOURCE_UNMANAGED"

            with pytest.raises(MigrationDrillError) as exc_dup:
                create_backup_batch(
                    session, mig_db, kb_dir, kb_manifest, batch1, batch_id="b2-batch-dup"
                )
            assert exc_dup.value.code == "BACKUP_BATCH_DIR_EXISTS"
            assert _sha256((batch1 / "batch_manifest.json").read_bytes()) == sha1

            # 2. 另建第二批并做单字段篡改、异批完整替换及单归档交换对照
            (kb_dir / "储能" / "新增.txt").write_text("第二批内容", encoding="utf-8")
            kb_manifest2 = scan_kb_directory(kb_dir)
            batch2 = tmp_path / "r1_b2_batch2"
            m2 = create_backup_batch(
                session, mig_db, kb_dir, kb_manifest2, batch2, batch_id="b2-batch-02"
            )
            sha2 = m2["manifest_sha256"]

            # 异批完整替换：传入 batch-01 的独立凭证指向 batch-02 目录 -> 拒绝
            with pytest.raises(MigrationDrillError) as exc_cross_batch:
                verify_backup_batch_integrity(
                    batch2, expected_batch_id="b2-batch-01", expected_manifest_sha256=sha1
                )
            assert exc_cross_batch.value.code in {
                "BATCH_MANIFEST_HASH_MISMATCH",
                "BATCH_ID_MISMATCH",
            }

            # 逐次只改清单 batch_id / alembic_revision / db_table_counts
            orig_manifest_raw = (batch1 / "batch_manifest.json").read_bytes()
            for field, bad_val in (
                ("batch_id", "forged-batch"),
                ("alembic_revision", "9999_fake"),
                ("db_table_counts", {**m1["db_table_counts"], "messages": 999}),
            ):
                tampered_dir = tmp_path / f"tampered_{field}"
                tampered_dir.mkdir()
                (tampered_dir / "database.dump").write_bytes(
                    (batch1 / "database.dump").read_bytes()
                )
                (tampered_dir / "kb_files.zip").write_bytes((batch1 / "kb_files.zip").read_bytes())
                obj = json.loads(orig_manifest_raw.decode("utf-8"))
                obj[field] = bad_val
                (tampered_dir / "batch_manifest.json").write_bytes(
                    json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
                )
                with pytest.raises(MigrationDrillError) as exc_t:
                    verify_backup_batch_integrity(
                        tampered_dir, expected_batch_id="b2-batch-01", expected_manifest_sha256=sha1
                    )
                assert exc_t.value.code in {
                    "BATCH_ID_MISMATCH",
                    "BATCH_METADATA_MISMATCH",
                    "BATCH_MANIFEST_HASH_MISMATCH",
                }

            # 交换两批之间的单个 database.dump 或 kb_files.zip -> 写前拒绝
            swap_dump = tmp_path / "swap_dump"
            swap_dump.mkdir()
            (swap_dump / "batch_manifest.json").write_bytes(orig_manifest_raw)
            (swap_dump / "kb_files.zip").write_bytes((batch1 / "kb_files.zip").read_bytes())
            # 模拟只替换 dump 为另一合法 PGDMP
            (swap_dump / "database.dump").write_bytes((batch2 / "database.dump").read_bytes())
            with pytest.raises(MigrationDrillError) as exc_sw_d:
                verify_backup_batch_integrity(
                    swap_dump, expected_batch_id="b2-batch-01", expected_manifest_sha256=sha1
                )
            assert exc_sw_d.value.code == "ARCHIVE_HASH_MISMATCH"

            swap_zip = tmp_path / "swap_zip"
            swap_zip.mkdir()
            (swap_zip / "batch_manifest.json").write_bytes(orig_manifest_raw)
            (swap_zip / "database.dump").write_bytes((batch1 / "database.dump").read_bytes())
            (swap_zip / "kb_files.zip").write_bytes((batch2 / "kb_files.zip").read_bytes())
            with pytest.raises(MigrationDrillError) as exc_sw_z:
                verify_backup_batch_integrity(
                    swap_zip, expected_batch_id="b2-batch-01", expected_manifest_sha256=sha1
                )
            assert exc_sw_z.value.code == "KB_ARCHIVE_HASH_MISMATCH"

            # 恢复 batch2 验证返回真实查询的表数与逐表行数
            rst_res = await restore_backup_batch(
                session,
                batch2,
                session.restore_db,
                tmp_path / "r1_b2_rst_kb",
                expected_batch_id="b2-batch-02",
                expected_manifest_sha256=sha2,
            )
            assert rst_res["table_count"] == 18
            assert rst_res["db_table_counts"] == m2["db_table_counts"]

        asyncio.run(_drill())


def test_b2_2_r1_blocker3_missing_fk_orphans_strict_json_nul_and_float32_bounds(
    tmp_path: Path,
) -> None:
    """R1 阻断 3：无外键约束孤儿、JSON [NaN]、U+0000、向量 1e100、整型越界及驱动异常脱敏。"""
    base_db = tmp_path / "r1_b3_base.db"
    writer, _ = _seed_synthetic_sqlite(base_db)
    writer.dispose()

    def _mutate(tag: str, mutator) -> Path:
        copy_db = tmp_path / f"r1_b3_{tag}.db"
        copy_db.write_bytes(base_db.read_bytes())
        conn = sqlite3.connect(str(copy_db))
        try:
            mutator(conn)
            conn.commit()
        finally:
            conn.close()
        return copy_db

    def _drop_msg_fk_and_orphan(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "CREATE TABLE messages_new ("
            "id VARCHAR(36) NOT NULL, "
            "session_id VARCHAR(36) NOT NULL, "
            "role VARCHAR(16) NOT NULL, "
            "content TEXT NOT NULL, "
            "citations JSON NOT NULL, "
            "created_at DATETIME NOT NULL)"
        )
        conn.execute("INSERT INTO messages_new SELECT * FROM messages")
        conn.execute("DROP TABLE messages")
        conn.execute("ALTER TABLE messages_new RENAME TO messages")
        conn.execute("CREATE UNIQUE INDEX uq_messages_id ON messages (id)")
        conn.execute("UPDATE messages SET session_id = 'orphan-conv-id'")

    cases = [
        ("missing_fk_orphan", _drop_msg_fk_and_orphan, "SOURCE_ORPHAN_FOREIGN_KEY"),
        (
            "json_nan",
            lambda c: c.execute("UPDATE messages SET citations = '[NaN]' WHERE id = 'msg-a-1'"),
            "SOURCE_INVALID_JSON",
        ),
        (
            "text_nul",
            lambda c: c.execute(
                "UPDATE messages SET content = ? WHERE id = 'msg-a-1'", ("bad\x00msg",)
            ),
            "SOURCE_INVALID_TEXT_NUL",
        ),
        (
            "json_nul",
            lambda c: c.execute(
                "UPDATE messages SET citations = ? WHERE id = 'msg-a-1'",
                (json.dumps([{"note": "a\x00b"}]),),
            ),
            "SOURCE_INVALID_TEXT_NUL",
        ),
        (
            "vector_1e100",
            lambda c: c.execute(
                "UPDATE document_chunks SET embedding = ? WHERE id = 'chk-0'",
                (json.dumps([1e100] + [0.1] * 511),),
            ),
            "SOURCE_VECTOR_OUT_OF_FLOAT32_RANGE",
        ),
        (
            "int_overflow",
            lambda c: c.execute("UPDATE feedback SET rating = ?", (2_147_483_648,)),
            "SOURCE_INTEGER_OUT_OF_RANGE",
        ),
    ]

    for tag, mutator, expected_code in cases:
        mut_db = _mutate(tag, mutator)
        snap = create_sqlite_readonly_snapshot(mut_db, tmp_path / f"r1_b3_snap_{tag}.db")
        with pytest.raises(MigrationDrillError) as exc:
            preflight_validate_sqlite_snapshot(
                snap.snapshot_path,
                expected_dimension=512,
                expected_signature=SYNTHETIC_SIGNATURE,
            )
        assert exc.value.code == expected_code, f"{tag} got {exc.value.code}"

    # 真实 PG 驱动写入异常脱敏：绕过预检写入超长字段，确认 PG_WRITE_FAILED 且不泄露 SQL 参数
    snap_ok = create_sqlite_readonly_snapshot(base_db, tmp_path / "r1_b3_snap_drv.db")
    ds = preflight_validate_sqlite_snapshot(
        snap_ok.snapshot_path, expected_dimension=512, expected_signature=SYNTHETIC_SIGNATURE
    )
    secret_overflow = "SECRET_ROW_OVERFLOW_" + ("Z" * 80)
    ds.tables_rows["user_accounts"][0]["role"] = secret_overflow

    session = PgDrillSession(work_dir=tmp_path / "r1_b3_drv_pg")
    with session:
        async def _check_driver_redaction() -> None:
            prepare_migrated_empty_pg_db(
                session, session.source_db, embedding_backend="onnx", embedding_dimension=512
            )
            with pytest.raises(MigrationDrillError) as exc_drv:
                await migrate_dataset_to_pg(session, session.source_db, ds)
            assert exc_drv.value.code == "PG_WRITE_FAILED"
            assert exc_drv.value.__cause__ is None
            rendered = (
                str(exc_drv.value)
                + "\n"
                + "".join(traceback.format_exception(exc_drv.value))
            )
            assert secret_overflow not in rendered
            assert session.password not in rendered

        asyncio.run(_check_driver_redaction())


def test_b2_2_r1_blocker4_kb_toctou_byte_mutation_blocks_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 阻断 4：扫描 I/O 错误与归档写入期间单字节变化必须阻断归档并拒绝发布。"""
    kb_dir = tmp_path / "r1_b4_kb"
    manifest = _seed_synthetic_kb_dir(kb_dir)
    target_file = kb_dir / "逆变器" / "通信" / "组串告警.txt"
    orig_bytes = target_file.read_bytes()

    orig_write = zipfile.ZipFile.write

    def _mutate_before_zip_read(
        self, filename, arcname=None, compress_type=None, compresslevel=None
    ):
        if Path(filename) == target_file:
            flipped = b"B" + orig_bytes[1:] if orig_bytes[:1] != b"B" else b"A" + orig_bytes[1:]
            assert len(flipped) == len(orig_bytes)
            target_file.write_bytes(flipped)
        return orig_write(
            self,
            filename,
            arcname=arcname,
            compress_type=compress_type,
            compresslevel=compresslevel,
        )

    monkeypatch.setattr(zipfile.ZipFile, "write", _mutate_before_zip_read)
    out_zip = tmp_path / "r1_b4_out.zip"
    with pytest.raises(MigrationDrillError) as exc:
        archive_kb_directory(kb_dir, out_zip, manifest)
    assert exc.value.code == "KB_DIRECTORY_MUTATED"
    assert not out_zip.exists()

    # 恢复原文件并验证 os.walk OSError 回调直接阻断扫描
    target_file.write_bytes(orig_bytes)

    def _walk_with_error(_top, *, followlinks=False, onerror=None):
        assert followlinks is False
        assert onerror is not None
        onerror(PermissionError("simulated walk io error"))
        return iter(())

    monkeypatch.setattr(os, "walk", _walk_with_error)
    with pytest.raises(MigrationDrillError) as exc_io:
        scan_kb_directory(kb_dir)
    assert exc_io.value.code == "KB_SCAN_IO_ERROR"


def test_b2_2_r1_gap_real_relogin_restored_antireplay_and_import_isolation(
    tmp_path: Path,
) -> None:
    """R1 验收缺口：独立导入隔离、真实登录与旧令牌失效、同时间消息读取及恢复库防重放。"""
    # 1. 独立子进程在含毒 .env 目录导入 sqlite_pg_migration，不加载 support_agent.db
    poison_dir = tmp_path / "poison_dotenv"
    poison_dir.mkdir()
    (poison_dir / ".env").write_text(
        "DATABASE_URL=invalid://bad:pass@127.0.0.1:1/bad\nEMBEDDING_DIMENSION=999\n",
        encoding="utf-8",
    )
    iso_env = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP")
        if k in os.environ
    }
    iso_env["PYTHONUTF8"] = "1"
    iso_env["PYTHONPATH"] = os.pathsep.join(
        [
            str(Path(__file__).resolve().parents[1] / "src"),
            str(Path(__file__).resolve().parents[1] / ".localdeps"),
        ]
    )
    imp_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, support_agent.sqlite_pg_migration; "
                "assert 'support_agent.db' not in sys.modules"
            ),
        ],
        cwd=str(poison_dir),
        env=iso_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert imp_proc.returncode == 0, imp_proc.stderr

    # 2. 独立恢复库上验证真实 FastAPI 登录、旧令牌 401、同时间消息返回及防重放
    source_db = tmp_path / "r1_gap_src.db"
    kb_dir = tmp_path / "r1_gap_kb"
    kb_manifest = _seed_synthetic_kb_dir(kb_dir)
    writer, meta = _seed_synthetic_sqlite(source_db)
    writer.dispose()

    snap = create_sqlite_readonly_snapshot(source_db, tmp_path / "r1_gap_snap.db")
    dataset = preflight_validate_sqlite_snapshot(
        snap.snapshot_path, expected_dimension=512, expected_signature=SYNTHETIC_SIGNATURE
    )

    session = PgDrillSession(work_dir=tmp_path / "r1_gap_pg")
    with session:
        async def _drill() -> None:
            mig_db = session.source_db
            prepare_migrated_empty_pg_db(
                session, mig_db, embedding_backend="onnx", embedding_dimension=512
            )
            await migrate_dataset_to_pg(session, mig_db, dataset)

            batch_dir = tmp_path / "r1_gap_batch"
            m = create_backup_batch(
                session, mig_db, kb_dir, kb_manifest, batch_dir, batch_id="gap-batch-01"
            )
            await restore_backup_batch(
                session,
                batch_dir,
                session.restore_db,
                tmp_path / "r1_gap_rst_kb",
                expected_batch_id="gap-batch-01",
                expected_manifest_sha256=m["manifest_sha256"],
            )
            rst_url = session.db_url(session.restore_db)

            # 在恢复库核对权限隔离与防重放
            backend = _SyntheticOnnx512Backend()
            rst_rag = await verify_rag_and_permissions(
                rst_url,
                backend=backend,
                queries=FIXED_QUERIES,
                authorized_user_id="usr-auth-01",
                unauthorized_user_id="usr-unauth-02",
                restricted_doc_id="doc-priv-02",
                disabled_chunk_id="chk-dis",
            )
            assert [hits[0] for hits in rst_rag["top2_by_query"]] == ["chk-0", "chk-1", "chk-2"]
            assert rst_rag["authorized_sees_restricted_doc"] is True
            assert rst_rag["unauthorized_sees_restricted_doc"] is False
            assert rst_rag["disabled_chunk_visible"] is False

            # 在独立业务副本上走 FastAPI 真实认证与会话查询（不污染前一步对账结果）
            from support_agent.config import Settings, get_settings
            from support_agent.db import get_db
            from support_agent.main import app
            from support_agent.services.auth import COOKIE_NAME

            rst_engine = create_async_engine(rst_url, poolclass=pool.NullPool)
            rst_factory = async_sessionmaker(rst_engine, expire_on_commit=False)

            async def _override_db():
                async with rst_factory() as db_sess:
                    yield db_sess

            override_settings = Settings(
                app_env="development",
                auth_enabled=True,
                knowledge_access_enabled=True,
                database_url=rst_url,
                embedding_backend="onnx",
                embedding_dimension=512,
                confirmation_secret="r1-gap-test-secret",
            )
            app.dependency_overrides[get_db] = _override_db
            app.dependency_overrides[get_settings] = lambda: override_settings
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:
                    # 旧登录令牌在恢复库必须失效（401）
                    async with httpx.AsyncClient(
                        transport=transport,
                        base_url="http://testserver",
                        cookies={COOKIE_NAME: "old-session-token-1"},
                    ) as old_client:
                        old_resp = await old_client.get("/sessions/conv-a-1")
                        assert old_resp.status_code == 401

                    # 原合成账号重新登录成功并读回同时间消息与附件顺序
                    login_resp = await client.post(
                        "/auth/login",
                        json={
                            "username": "pv-user-a",
                            "password": meta["passwords"]["pv-user-a"],
                        },
                    )
                    assert login_resp.status_code == 200
                    sess_resp = await client.get("/sessions/conv-a-1")
                    assert sess_resp.status_code == 200
                    sess_body = sess_resp.json()
                    msg_ids = [item["id"] for item in sess_body["messages"]]
                    assert set(msg_ids) == {"msg-a-1", "msg-a-2"}
                    msg_map = {item["id"]: item for item in sess_body["messages"]}
                    assert [img["id"] for img in msg_map["msg-a-1"]["images"]] == ["img-0", "img-1"]

                    # 跨账号用户 B 不得读取用户 A 会话
                    login_b = await client.post(
                        "/auth/login",
                        json={
                            "username": "pv-user-b",
                            "password": meta["passwords"]["pv-user-b"],
                        },
                    )
                    assert login_b.status_code == 200
                    cross_resp = await client.get("/sessions/conv-a-1")
                    assert cross_resp.status_code == 404

                # 恢复库验证未决输入与已消费令牌防重放
                async with rst_factory() as db_sess:
                    rcpt = await db_sess.get(InputReceipt, "rcpt-pending-1")
                    assert rcpt is not None and rcpt.state == "started"
                    db_sess.add(
                        ConsumedConfirmationToken(
                            token_hash=token_hash("consumed-ticket-token-1"),
                            user_id="usr-auth-01",
                            ticket_id="tkt-1",
                        )
                    )
                    with pytest.raises(IntegrityError):
                        await db_sess.commit()
                    await db_sess.rollback()
            finally:
                app.dependency_overrides.clear()
                await rst_engine.dispose()

        asyncio.run(_drill())


def test_b2_2_r2_restore_failure_boundaries_and_atomic_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 全边界：暂存篡改禁发布、pg_restore 异常/丢响/非零、空目录恢复与第三方占用保护。"""
    import shutil
    import subprocess as sp

    from support_agent.pg_restore_drill import DrillStageError

    source_db = tmp_path / "r2_src.db"
    kb_dir = tmp_path / "r2_kb"
    kb_manifest = _seed_synthetic_kb_dir(kb_dir)
    writer, _ = _seed_synthetic_sqlite(source_db)
    writer.dispose()

    snap = create_sqlite_readonly_snapshot(source_db, tmp_path / "r2_snap.db")
    dataset = preflight_validate_sqlite_snapshot(
        snap.snapshot_path, expected_dimension=512, expected_signature=SYNTHETIC_SIGNATURE
    )

    session = PgDrillSession(work_dir=tmp_path / "r2_pg")
    with session:
        async def _drill() -> None:
            mig_db = session.source_db
            prepare_migrated_empty_pg_db(
                session, mig_db, embedding_backend="onnx", embedding_dimension=512
            )
            await migrate_dataset_to_pg(session, mig_db, dataset)

            batch_dir = tmp_path / "r2_batch"
            m = create_backup_batch(
                session, mig_db, kb_dir, kb_manifest, batch_dir, batch_id="r2-batch-01"
            )
            sha = m["manifest_sha256"]

            def _new_db(tag: str) -> str:
                name = f"smartpv_r2_{tag}_{session.run_id[:6]}"
                session.register_target_database(name)
                session.create_empty_database(name)
                return name

            # 1. 阻断 A：on_before_publish 修改 .kb_restore_stage_* 首个文件并正常返回
            parent_a = tmp_path / "r2_case_a"
            parent_a.mkdir()
            target_kb_a = parent_a / "published_kb"
            first_rel = sorted(kb_manifest)[0]

            def _tamper_staging() -> None:
                stages = list(parent_a.glob(".kb_restore_stage_*"))
                assert len(stages) == 1
                f = stages[0] / first_rel
                raw = f.read_bytes()
                f.write_bytes((b"Z" if raw[:1] != b"Z" else b"Y") + raw[1:])

            with pytest.raises(MigrationDrillError) as exc_a:
                await restore_backup_batch(
                    session,
                    batch_dir,
                    session.restore_db,
                    target_kb_a,
                    expected_batch_id="r2-batch-01",
                    expected_manifest_sha256=sha,
                    on_before_publish=_tamper_staging,
                )
            assert exc_a.value.code == "KB_RESTORE_MISMATCH"
            assert not target_kb_a.exists()
            assert list(parent_a.glob(".kb_restore_stage_*")) == []
            with pytest.raises(MigrationDrillError) as exc_a_reuse:
                await restore_backup_batch(
                    session,
                    batch_dir,
                    session.restore_db,
                    target_kb_a,
                    expected_batch_id="r2-batch-01",
                    expected_manifest_sha256=sha,
                )
            assert exc_a_reuse.value.code == "RESTORE_TARGET_QUARANTINED"

            # 2. 阻断 B1：pg_restore 抛 TimeoutError（未写入）-> 脱敏封装、无暂存残留、同库可重试
            parent_b1 = tmp_path / "r2_case_b1"
            parent_b1.mkdir()
            target_kb_b1 = parent_b1 / "kb_b1"
            orig_exec = session.exec_pg_tool

            def _timeout_no_write(cmd_args, *, stdin_bytes=None, text_mode=True):
                if cmd_args and cmd_args[0] == "pg_restore":
                    raise TimeoutError("simulated pg_restore timeout")
                return orig_exec(cmd_args, stdin_bytes=stdin_bytes, text_mode=text_mode)

            session.exec_pg_tool = _timeout_no_write  # type: ignore[method-assign]
            try:
                with pytest.raises(MigrationDrillError) as exc_b1:
                    await restore_backup_batch(
                        session,
                        batch_dir,
                        session.fault_db,
                        target_kb_b1,
                        expected_batch_id="r2-batch-01",
                        expected_manifest_sha256=sha,
                    )
                assert exc_b1.value.code == "PG_RESTORE_TOOL_ERROR"
                assert "template0 基线" in str(exc_b1.value)
                assert list(parent_b1.glob(".kb_restore_stage_*")) == []
            finally:
                session.exec_pg_tool = orig_exec  # type: ignore[method-assign]

            # 确认同一 fault_db 因基线核验通过可直接重试成功
            b1_retry = await restore_backup_batch(
                session,
                batch_dir,
                session.fault_db,
                target_kb_b1,
                expected_batch_id="r2-batch-01",
                expected_manifest_sha256=sha,
            )
            assert b1_retry["ok"] is True
            assert b1_retry["stage"] == "published"

            # 3. 阻断 B2：pg_restore 服务端已提交后响应丢失抛 TimeoutError -> 自动隔离禁止复用
            db_b2 = _new_db("b2")
            parent_b2 = tmp_path / "r2_case_b2"
            parent_b2.mkdir()
            target_kb_b2 = parent_b2 / "kb_b2"

            def _commit_then_timeout(cmd_args, *, stdin_bytes=None, text_mode=True):
                res = orig_exec(cmd_args, stdin_bytes=stdin_bytes, text_mode=text_mode)
                if cmd_args and cmd_args[0] == "pg_restore":
                    assert res.returncode == 0
                    raise TimeoutError("lost response after commit")
                return res

            session.exec_pg_tool = _commit_then_timeout  # type: ignore[method-assign]
            try:
                with pytest.raises(MigrationDrillError) as exc_b2:
                    await restore_backup_batch(
                        session,
                        batch_dir,
                        db_b2,
                        target_kb_b2,
                        expected_batch_id="r2-batch-01",
                        expected_manifest_sha256=sha,
                    )
                assert exc_b2.value.code == "PG_RESTORE_TOOL_ERROR"
                assert "已隔离禁止复用" in str(exc_b2.value)
                assert not target_kb_b2.exists()
                assert list(parent_b2.glob(".kb_restore_stage_*")) == []
            finally:
                session.exec_pg_tool = orig_exec  # type: ignore[method-assign]

            with pytest.raises(MigrationDrillError) as exc_b2_reuse:
                await restore_backup_batch(
                    session,
                    batch_dir,
                    db_b2,
                    target_kb_b2,
                    expected_batch_id="r2-batch-01",
                    expected_manifest_sha256=sha,
                )
            assert exc_b2_reuse.value.code == "RESTORE_TARGET_QUARANTINED"

            # 4. 阻断 B3：DrillStageError + 基线核查失败 + rmtree 失败 -> 保留首因与清理未核实
            db_b3 = _new_db("b3")
            parent_b3 = tmp_path / "r2_case_b3"
            parent_b3.mkdir()
            orig_collect = session._collect_database_user_objects
            orig_rmtree = shutil.rmtree
            collect_calls = [0]

            def _drill_stage_err(cmd_args, *, stdin_bytes=None, text_mode=True):
                if cmd_args and cmd_args[0] == "pg_restore":
                    raise DrillStageError("pg_tool", "DOCKER_UNAVAILABLE", "lost pipe")
                return orig_exec(cmd_args, stdin_bytes=stdin_bytes, text_mode=text_mode)

            def _fail_second_collect(db_name: str):
                collect_calls[0] += 1
                if collect_calls[0] >= 2 and db_name == db_b3:
                    raise RuntimeError("baseline probe failed")
                return orig_collect(db_name)

            def _noop_rmtree(path, *args, **kwargs):
                if ".kb_restore_stage_" in str(path):
                    return None
                return orig_rmtree(path, *args, **kwargs)

            session.exec_pg_tool = _drill_stage_err  # type: ignore[method-assign]
            session._collect_database_user_objects = _fail_second_collect  # type: ignore[method-assign]
            monkeypatch.setattr(shutil, "rmtree", _noop_rmtree)
            try:
                with pytest.raises(MigrationDrillError) as exc_b3:
                    await restore_backup_batch(
                        session,
                        batch_dir,
                        db_b3,
                        parent_b3 / "kb_b3",
                        expected_batch_id="r2-batch-01",
                        expected_manifest_sha256=sha,
                    )
                assert exc_b3.value.code == "RESTORE_CLEANUP_UNVERIFIED"
                assert "KB_STAGING_RESIDUAL" in str(exc_b3.value)
                assert isinstance(exc_b3.value.original_error, MigrationDrillError)
                assert exc_b3.value.original_error.code == "PG_RESTORE_TOOL_ERROR"
            finally:
                session.exec_pg_tool = orig_exec  # type: ignore[method-assign]
                session._collect_database_user_objects = orig_collect  # type: ignore[method-assign]
                monkeypatch.setattr(shutil, "rmtree", orig_rmtree)
                for leftover in parent_b3.glob(".kb_restore_stage_*"):
                    orig_rmtree(leftover, ignore_errors=True)

            with pytest.raises(MigrationDrillError) as exc_b3_reuse:
                await restore_backup_batch(
                    session,
                    batch_dir,
                    db_b3,
                    parent_b3 / "kb_b3",
                    expected_batch_id="r2-batch-01",
                    expected_manifest_sha256=sha,
                )
            assert exc_b3_reuse.value.code == "RESTORE_TARGET_QUARANTINED"

            # 5. 非零退出但基线检查失败 -> 不误报回滚成功，隔离目标库禁止复用
            db_nz = _new_db("nz")
            parent_nz = tmp_path / "r2_case_nz"
            parent_nz.mkdir()
            collect_nz = [0]

            def _nonzero_restore(cmd_args, *, stdin_bytes=None, text_mode=True):
                if cmd_args and cmd_args[0] == "pg_restore":
                    return sp.CompletedProcess(cmd_args, 1, stdout=b"", stderr=b"boom")
                return orig_exec(cmd_args, stdin_bytes=stdin_bytes, text_mode=text_mode)

            def _fail_nz_collect(db_name: str):
                collect_nz[0] += 1
                if collect_nz[0] >= 2 and db_name == db_nz:
                    raise RuntimeError("baseline check broken")
                return orig_collect(db_name)

            session.exec_pg_tool = _nonzero_restore  # type: ignore[method-assign]
            session._collect_database_user_objects = _fail_nz_collect  # type: ignore[method-assign]
            try:
                with pytest.raises(MigrationDrillError) as exc_nz:
                    await restore_backup_batch(
                        session,
                        batch_dir,
                        db_nz,
                        parent_nz / "kb_nz",
                        expected_batch_id="r2-batch-01",
                        expected_manifest_sha256=sha,
                    )
                assert exc_nz.value.code == "PG_RESTORE_FAILED"
                assert "已隔离禁止复用" in str(exc_nz.value)
                assert list(parent_nz.glob(".kb_restore_stage_*")) == []
            finally:
                session.exec_pg_tool = orig_exec  # type: ignore[method-assign]
                session._collect_database_user_objects = orig_collect  # type: ignore[method-assign]

            with pytest.raises(MigrationDrillError) as exc_nz_reuse:
                await restore_backup_batch(
                    session,
                    batch_dir,
                    db_nz,
                    parent_nz / "kb_nz",
                    expected_batch_id="r2-batch-01",
                    expected_manifest_sha256=sha,
                )
            assert exc_nz_reuse.value.code == "RESTORE_TARGET_QUARANTINED"

            # 6. 原空目标目录在 rename 失败后应被恢复为空目录，暂存目录已清理且库已隔离
            db_rn = _new_db("rn")
            parent_rn = tmp_path / "r2_case_rn"
            empty_target = parent_rn / "empty_kb"
            empty_target.mkdir(parents=True)
            orig_rename = Path.rename

            def _fail_publish_rename(self: Path, target: Path):
                if target == empty_target and ".kb_restore_stage_" in self.name:
                    raise OSError("simulated rename failure")
                return orig_rename(self, target)

            monkeypatch.setattr(Path, "rename", _fail_publish_rename)
            try:
                with pytest.raises(MigrationDrillError) as exc_rn:
                    await restore_backup_batch(
                        session,
                        batch_dir,
                        db_rn,
                        empty_target,
                        expected_batch_id="r2-batch-01",
                        expected_manifest_sha256=sha,
                    )
                assert exc_rn.value.code == "KB_PUBLISH_FAILED"
                assert empty_target.is_dir() and list(empty_target.iterdir()) == []
                assert list(parent_rn.glob(".kb_restore_stage_*")) == []
            finally:
                monkeypatch.setattr(Path, "rename", orig_rename)

            # 7. 发布前第三方占用目标目录 -> 保护第三方文件不被删除、清理暂存并隔离库
            db_tp = _new_db("tp")
            parent_tp = tmp_path / "r2_case_tp"
            parent_tp.mkdir()
            tp_target = parent_tp / "occupied_later"

            def _third_party_occupy() -> None:
                tp_target.mkdir(parents=True, exist_ok=True)
                (tp_target / "third_party.txt").write_bytes(b"protect-me")

            with pytest.raises(MigrationDrillError) as exc_tp:
                await restore_backup_batch(
                    session,
                    batch_dir,
                    db_tp,
                    tp_target,
                    expected_batch_id="r2-batch-01",
                    expected_manifest_sha256=sha,
                    on_before_publish=_third_party_occupy,
                )
            assert exc_tp.value.code == "KB_RESTORE_TARGET_NOT_EMPTY"
            assert (tp_target / "third_party.txt").read_bytes() == b"protect-me"
            assert list(parent_tp.glob(".kb_restore_stage_*")) == []

        asyncio.run(_drill())
