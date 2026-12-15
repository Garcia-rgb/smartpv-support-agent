"""Compare baseline, local reranking, and bounded rewrite on an isolated corpus."""

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from run_acceptance import ROOT, ingest_benchmark_files


async def run(args) -> None:
    from support_agent.desktop_runtime import prefer_python_sqlalchemy

    prefer_python_sqlalchemy()
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from support_agent.config import Settings, get_settings
    from support_agent.db import Base
    from support_agent.services.benchmark import run_benchmark, validate_suite
    from support_agent.services.rag import RAGService

    suite = json.loads(args.benchmark.read_text(encoding="utf-8-sig"))
    validate_suite(suite)
    if args.live_library:
        settings = get_settings().model_copy(update={
            "allow_remote_llm": False, "reranker_backend": "none", "agentic_rag_enabled": False,
        })
    else:
        settings = Settings(
            _env_file=None, allow_remote_llm=False, reranker_backend="none",
            agentic_rag_enabled=False, local_llm_model=None,
        )
    if args.local_rewrite:
        configured = get_settings()
        if not configured.local_llm_enabled:
            raise ValueError("未配置回环地址上的本地 Qwen")
        settings = settings.model_copy(update={
            "local_llm_base_url": configured.local_llm_base_url,
            "local_llm_model": configured.local_llm_model,
            "local_llm_api_key": configured.local_llm_api_key,
        })
    if args.model_path:
        if not (args.model_path / "tokenizer.json").is_file() or not any(
            (args.model_path / name).is_file() for name in ("model.onnx", "onnx/model.onnx")
        ):
            raise ValueError("精排模型目录缺少 tokenizer.json 或 model.onnx")
        from support_agent.services.reranker import OnnxCrossEncoder

        OnnxCrossEncoder(args.model_path).score("probe", ["offline check"])
    modes = {"baseline": settings}
    if args.model_path:
        ranked = settings.model_copy(update={
            "reranker_backend": "onnx", "reranker_model_path": args.model_path,
        })
        modes["reranker"] = ranked
        modes["reranker_rewrite"] = ranked.model_copy(update={"agentic_rag_enabled": True})
    result = {
        "rewrite_backend": "local_model" if args.local_rewrite else "local_rules",
        "missing": [] if args.model_path else ["reranker", "reranker_rewrite"],
        "modes": {},
    }
    with tempfile.TemporaryDirectory() as temp:
        url = settings.database_url if args.live_library else (
            "sqlite+aiosqlite:///" + str(Path(temp) / "ab.db")
        )
        engine = create_async_engine(url)
        try:
            if not args.live_library:
                async with engine.begin() as connection:
                    await connection.run_sync(Base.metadata.create_all)
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                rag = RAGService(db, settings=settings)
                if not args.live_library:
                    for doc in suite.get("documents", []):
                        await rag.ingest(doc["filename"], "text/markdown",
                                         doc["text"].encode(), visibility="private")
                    if args.corpus_dir or args.corpus_file:
                        await ingest_benchmark_files(rag, args.corpus_dir, args.corpus_file)
                for name, config in modes.items():
                    await rag.cache.invalidate()
                    result["modes"][name] = await run_benchmark(
                        db, suite, config, retrieval_only=True,
                    )
        finally:
            await engine.dispose()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print("Mode                    Recall@3   Top-1    P50 ms    P95 ms")
    for name, report in result["modes"].items():
        columns = (report[key] for key in ("recall_at_3", "top_1", "p50_ms", "p95_ms"))
        values = " ".join(f"{v:9.2f}" if v is not None else "      N/A" for v in columns)
        print(f"{name:24}{values}")
    if result["missing"]:
        print("Provide --model-path to test reranker modes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", type=Path,
                        default=ROOT / "tests/fixtures/tier1_synthetic_benchmark.json")
    parser.add_argument("--model-path", type=Path)
    parser.add_argument("--corpus-dir", type=Path)
    parser.add_argument("--corpus-file", type=Path, action="append", default=[])
    parser.add_argument("--live-library", action="store_true")
    parser.add_argument("--local-rewrite", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args()))
