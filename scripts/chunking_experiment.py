"""切块参数对照实验：每组参数使用独立登记的一次性 PostgreSQL 16 数据库。

实验口径：
- 父进程通过 PgDrillSession 启动一次性 PG16 容器，为每组 (chunk_size, overlap)
  创建独立空库（命名 chunk_exp_<size>_<overlap>_<hex>）并独立执行 Alembic 迁移。
- 子进程 _worker 必须校验临时归属凭证文件与 SUPPORT_AGENT_EXPERIMENT_TOKEN，
  且只接受全空的新实验库，严禁继承业务数据库或对业务表执行 DELETE / drop_all。
- 评测集在任何数据库访问之前先解析校验；坏输入直接失败且不触碰数据库。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

DEFAULT_CONFIGS = "300/50,700/100,1200/150"
DEFAULT_DATASET = Path(r"D:\资料汇总\拓展资料\检索质量评测.jsonl")
DEFAULT_EXTRA = (Path(r"D:\资料汇总\拓展资料\第3册-交直流屏柜原理.md"),)
WORKDIR = Path(".chunking-experiment")
EXPERIMENT_OWNER_TAG = "smartpv-chunking-experiment"
EXPERIMENT_DB_PREFIX = "chunk_exp_"
EXPERIMENT_TOKEN_ENV = "SUPPORT_AGENT_EXPERIMENT_TOKEN"


def load_dataset(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        raw = json.loads(line)
        keywords = raw.get("expect_keyword") or raw.get("expected_keywords") or []
        if isinstance(keywords, str):
            keywords = [keywords]
        rows.append({"question": raw["question"], "keywords": list(keywords)})
    return rows


def parse_configs(text: str) -> list[tuple[int, int]]:
    configs = []
    for item in text.split(","):
        size, overlap = item.strip().split("/")
        configs.append((int(size), int(overlap)))
    return configs


def _verify_experiment_ownership(
    ownership_file: Path | None,
    database_url: str,
) -> dict[str, Any]:
    """Fail closed unless worker runs against a freshly provisioned owned experiment DB."""
    if ownership_file is None or not ownership_file.is_file():
        raise RuntimeError(
            "EXPERIMENT_TARGET_UNTRUSTED: 缺少实验数据库归属凭证文件，拒绝直接执行 worker。"
        )
    env_token = (os.environ.get(EXPERIMENT_TOKEN_ENV) or "").strip()
    if not env_token:
        raise RuntimeError(
            "EXPERIMENT_TARGET_UNTRUSTED: 缺少实验归属令牌，拒绝访问任何数据库。"
        )
    try:
        claim = json.loads(ownership_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            "EXPERIMENT_TARGET_UNTRUSTED: 实验归属凭证损坏，拒绝访问任何数据库。"
        ) from exc

    if not isinstance(claim, dict) or claim.get("owner_tag") != EXPERIMENT_OWNER_TAG:
        raise RuntimeError(
            "EXPERIMENT_TARGET_UNTRUSTED: 实验归属标识不匹配，拒绝访问非实验目标。"
        )
    claimed_token = str(claim.get("ownership_token") or "")
    if not claimed_token or not hmac.compare_digest(claimed_token, env_token):
        raise RuntimeError(
            "EXPERIMENT_TARGET_UNTRUSTED: 实验归属令牌不匹配，拒绝访问非实验目标。"
        )

    try:
        parsed = make_url(database_url)
    except Exception as exc:
        raise RuntimeError("EXPERIMENT_TARGET_UNTRUSTED: DATABASE_URL 无效。") from exc
    backend = (parsed.get_backend_name() or "").lower()
    db_name = (parsed.database or "").strip()
    if backend != "postgresql" or not db_name.startswith(EXPERIMENT_DB_PREFIX):
        raise RuntimeError(
            "EXPERIMENT_TARGET_UNTRUSTED: 切块实验仅允许使用 chunk_exp_ 前缀的独立 PG 库。"
        )
    if str(claim.get("database_name") or "") != db_name:
        raise RuntimeError(
            "EXPERIMENT_TARGET_UNTRUSTED: 目标数据库名与归属凭证登记不一致。"
        )
    return claim


async def _worker(
    source: Path,
    dataset: Path,
    chunk_size: int,
    overlap: int,
    out: Path,
    extras: tuple[Path, ...] = (),
    *,
    ownership_file: Path | None = None,
) -> None:
    """在隔离且经核验的全空一次性 PG 库上跑一组参数（严禁清表或删表）。"""
    raw_url = (os.environ.get("DATABASE_URL") or "").strip()
    _verify_experiment_ownership(ownership_file, raw_url)

    # 先校验输入文件与评测集，坏输入绝不连接或写入数据库。
    if not source.is_dir():
        raise FileNotFoundError(f"语料目录不存在：{source}")
    rows = load_dataset(dataset)
    scored_rows = [row for row in rows if row["keywords"]]
    if not scored_rows:
        raise ValueError("评测集不包含任何带关键词标注的样本。")

    from support_agent.desktop_runtime import prefer_python_sqlalchemy

    prefer_python_sqlalchemy()
    from sqlalchemy import func, select

    from support_agent.config import Settings
    from support_agent.db import Base, SessionFactory, engine, verify_runtime_database_ready
    from support_agent.models import DocumentChunk
    from support_agent.services.agent import SupportAgent
    from support_agent.services.rag import RAGService
    from support_agent.services.semantic import get_embedding_backend

    settings = Settings()
    await verify_runtime_database_ready(settings, allow_legacy_sqlite=False)

    # 强制核验全部 18 张业务表均为空；严禁 DELETE 或 drop_all。
    async with engine.connect() as connection:
        for table in Base.metadata.sorted_tables:
            count = await connection.scalar(select(func.count()).select_from(table))
            if int(count or 0) != 0:
                raise RuntimeError(
                    f"EXPERIMENT_TARGET_NOT_EMPTY: 目标表 {table.name} 非空，禁止实验写入。"
                )

    backend = get_embedding_backend()
    print(f"[{chunk_size}/{overlap}] 向量后端 {backend.signature}")

    extras_used = 0
    async with SessionFactory() as db:
        rag = RAGService(db, chunk_size=chunk_size, overlap=overlap, backend=backend)
        report_res = await rag.ingest_smartpv_corpus(source)
        print(
            f"[{chunk_size}/{overlap}] 导入 文档 {report_res.documents_created} / "
            f"片段 {report_res.chunks_created}"
        )
        for extra in extras:
            if not extra.exists():
                print(f"[{chunk_size}/{overlap}] 附加文档不存在，跳过：{extra}")
                continue
            _, extra_chunks, skipped = await rag.ingest(
                extra.name, "text/markdown", extra.read_bytes()
            )
            extras_used += 1
            print(
                f"[{chunk_size}/{overlap}] 附加 {extra.name} -> {extra_chunks} 片段"
                f"（已存在跳过={skipped}）"
            )

        agent = SupportAgent(db, settings)
        details = []
        for row in scored_rows:
            hits = await agent.retrieve(row["question"])
            contents = [hit.chunk.content for hit in hits]
            rank = 0
            for index, content in enumerate(contents, start=1):
                if any(word.lower() in content.lower() for word in row["keywords"]):
                    rank = index
                    break
            details.append(
                {
                    "question": row["question"],
                    "keywords": row["keywords"],
                    "rank": rank,
                    "hits": len(hits),
                    "top_score": round(hits[0].score, 4) if hits else 0.0,
                }
            )

        chunk_count = await db.scalar(select(func.count()).select_from(DocumentChunk)) or 0
        avg_chars = await db.scalar(select(func.avg(func.length(DocumentChunk.content)))) or 0.0

    total = len(details)
    result = {
        "chunk_size": chunk_size,
        "overlap": overlap,
        "backend": backend.signature,
        "top_k": settings.retrieval_top_k,
        "tuning": settings.tuning_snapshot(),
        "suite_sha256": hashlib.sha256(dataset.read_bytes()).hexdigest(),
        "documents": report_res.documents_created + extras_used,
        "chunks": int(chunk_count),
        "avg_chunk_chars": round(float(avg_chars), 1),
        "samples": total,
        "hit_at_1": round(sum(1 for item in details if item["rank"] == 1) / total, 4),
        "hit_at_3": round(sum(1 for item in details if 0 < item["rank"] <= 3) / total, 4),
        "hit_at_5": round(sum(1 for item in details if 0 < item["rank"] <= 5) / total, 4),
        "mrr": round(sum(1 / item["rank"] for item in details if item["rank"]) / total, 4),
        "empty_results": sum(1 for item in details if item["hits"] == 0),
        "details": details,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[{chunk_size}/{overlap}] 片段 {result['chunks']} | "
        f"hit@1 {result['hit_at_1']:.3f} | hit@3 {result['hit_at_3']:.3f} | "
        f"hit@5 {result['hit_at_5']:.3f} | MRR {result['mrr']:.3f} | "
        f"空结果 {result['empty_results']}"
    )


def run_config(
    source: Path,
    dataset: Path,
    chunk_size: int,
    overlap: int,
    extras: tuple[Path, ...],
    *,
    workdir: Path | None = None,
    embedding_backend: str | None = None,
    embedding_dimension: int | None = None,
) -> Path:
    """为单组参数创建独立一次性 PG16 容器与迁移空库，完成后自动核验清理。"""
    # 在启动容器前先校验输入，避免坏输入浪费容器资源。
    if not source.is_dir():
        raise FileNotFoundError(f"语料目录不存在：{source}")
    rows = load_dataset(dataset)
    if not any(row["keywords"] for row in rows):
        raise ValueError("评测集不包含任何带关键词标注的样本。")

    from support_agent.pg_restore_drill import PgDrillSession
    from support_agent.sqlite_pg_migration import prepare_migrated_empty_pg_db

    target_workdir = workdir or WORKDIR
    target_workdir.mkdir(parents=True, exist_ok=True)
    out = target_workdir / f"{chunk_size}-{overlap}.json"

    backend = (embedding_backend or os.environ.get("EMBEDDING_BACKEND") or "hash").lower()
    raw_dim = (
        str(embedding_dimension)
        if embedding_dimension is not None
        else os.environ.get("EMBEDDING_DIMENSION")
    )
    dim = int(raw_dim) if (raw_dim and raw_dim.isdigit()) else (512 if backend == "onnx" else 384)

    db_name = f"{EXPERIMENT_DB_PREFIX}{chunk_size}_{overlap}_{secrets.token_hex(4)}"
    ownership_token = secrets.token_hex(24)

    with (
        tempfile.TemporaryDirectory(prefix="smartpv-chunk-exp-") as tmp_dir,
        PgDrillSession() as session,
    ):
        session.register_target_database(db_name)
        session.create_empty_database(db_name)
        db_url = prepare_migrated_empty_pg_db(
            session,
            db_name,
            embedding_backend=backend,
            embedding_dimension=dim,
        )
        ownership_path = Path(tmp_dir) / "ownership.json"
        ownership_path.write_text(
            json.dumps(
                {
                    "owner_tag": EXPERIMENT_OWNER_TAG,
                    "run_id": session.run_id,
                    "database_name": db_name,
                    "ownership_token": ownership_token,
                }
            ),
            encoding="utf-8",
        )
        env = os.environ.copy()
        repo_root = Path(__file__).resolve().parents[1]
        env["PYTHONPATH"] = os.pathsep.join(
            [
                str(repo_root / "src"),
                str(repo_root / ".localdeps"),
                str(repo_root / ".localdeps" / "win32"),
                str(repo_root / ".localdeps" / "win32" / "lib"),
            ]
        )
        env.pop("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", None)
        env["DATABASE_URL"] = db_url
        env["AUTO_CREATE_SCHEMA"] = "false"
        env["EMBEDDING_BACKEND"] = backend
        env["EMBEDDING_DIMENSION"] = str(dim)
        env["CHUNK_SIZE"] = str(chunk_size)
        env["CHUNK_OVERLAP"] = str(overlap)
        env["REDIS_URL"] = ""
        env[EXPERIMENT_TOKEN_ENV] = ownership_token

        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--single",
            str(chunk_size),
            str(overlap),
            "--source",
            str(source.resolve()),
            "--dataset",
            str(dataset.resolve()),
            "--out",
            str(out.resolve()),
            "--ownership-file",
            str(ownership_path.resolve()),
        ]
        for extra in extras:
            command.extend(["--extra", str(extra.resolve())])
        subprocess.run(command, env=env, check=True)
    return out


def report() -> None:
    files = sorted(WORKDIR.glob("*.json"), key=lambda p: json.loads(p.read_text())["chunk_size"])
    if not files:
        raise SystemExit("还没有结果，先跑一次实验")
    rows = [json.loads(path.read_text(encoding="utf-8")) for path in files]
    header = (
        f"{'chunk/overlap':>14} | {'片段数':>6} | {'均长':>7} | {'hit@1':>6} | "
        f"{'hit@3':>6} | {'hit@5':>6} | {'MRR':>6} | {'空结果':>6}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        label = f"{row['chunk_size']}/{row['overlap']}"
        print(
            f"{label:>14} | {row['chunks']:>6} | {row['avg_chunk_chars']:>7.0f} | "
            f"{row['hit_at_1']:>6.3f} | "
            f"{row['hit_at_3']:>6.3f} | {row['hit_at_5']:>6.3f} | {row['mrr']:>6.3f} | "
            f"{row['empty_results']:>6}"
        )
    print()
    print(f"样本数 {rows[0]['samples']}（带 expect_keyword 的条目），top_k={rows[0]['top_k']}")
    print(f"向量后端 {rows[0]['backend']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="切块参数对照实验（独立一次性 PG 库）")
    parser.add_argument("--source", type=Path, default=Path(r"D:\资料汇总"))
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--configs", default=DEFAULT_CONFIGS)
    parser.add_argument(
        "--extra",
        type=Path,
        action="append",
        default=None,
        help="分卷目录之外的附加文档，可重复；默认带上第3册",
    )
    parser.add_argument("--report", action="store_true", help="只汇总已有结果")
    parser.add_argument("--single", nargs=2, metavar=("CHUNK_SIZE", "OVERLAP"), default=None)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--ownership-file", type=Path, default=None)
    args = parser.parse_args()

    extras = tuple(args.extra) if args.extra else DEFAULT_EXTRA

    if args.report:
        report()
        return

    if args.single:
        import asyncio

        size, overlap = int(args.single[0]), int(args.single[1])
        out = args.out or (WORKDIR / f"{size}-{overlap}.json")
        asyncio.run(
            _worker(
                args.source,
                args.dataset,
                size,
                overlap,
                out,
                extras,
                ownership_file=args.ownership_file,
            )
        )
        return

    for size, overlap in parse_configs(args.configs):
        print(f"=== 切块 {size}/{overlap} ===")
        run_config(args.source, args.dataset, size, overlap, extras)
    print()
    report()


if __name__ == "__main__":
    main()
