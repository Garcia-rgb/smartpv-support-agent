"""Run synthetic isolated acceptance or explicitly select a local real-case suite."""

import argparse
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / ".localdeps")]


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


async def run(args):
    _configure_stdio_utf8()
    from support_agent.desktop_runtime import prefer_python_sqlalchemy
    prefer_python_sqlalchemy()
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from support_agent import __version__
    from support_agent.config import Settings, get_settings
    from support_agent.db import Base
    from support_agent.services.acceptance import run_acceptance
    from support_agent.services.benchmark import run_benchmark, validate_suite
    from support_agent.services.rag import RAGService
    from support_agent.services.task_evaluation import run_task_evaluation, validate_task_suite

    task_eval_file = getattr(args, "task_eval", None)
    eval_mode = getattr(args, "mode", None)
    if task_eval_file and args.benchmark:
        raise ValueError("--task-eval 与 --benchmark 不能同时使用")
    if task_eval_file and args.live_library:
        raise ValueError("--task-eval 仅允许在临时隔离库运行，不能使用 --live-library")
    if args.live_library and eval_mode == "application_e2e":
        raise ValueError("--mode application_e2e 会写入会话数据，禁止与 --live-library 同用")

    if task_eval_file:
        task_suite = json.loads(task_eval_file.read_text(encoding="utf-8-sig"))
        validate_task_suite(task_suite)
        if args.validate_only:
            print(f"Task suite schema OK: {len(task_suite['tasks'])} tasks")
            return 0
        base_settings = Settings(
            _env_file=None,
            privacy_routing_enabled=True,
            embedding_backend="hash",
            allow_remote_llm=False,
            llm_base_url=None,
            llm_api_key=None,
            llm_model=None,
            local_llm_base_url=None,
            local_llm_model=None,
            public_search_api_key=None,
            approved_remote_payloads=None,
            redis_url=None,
            otel_exporter_otlp_endpoint=None,
        )
        report = await run_task_evaluation(task_suite, settings=base_settings)
        report["suite_sha256"] = hashlib.sha256(task_eval_file.read_bytes()).hexdigest()
        report["version"] = __version__
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        impl_only = bool(getattr(args, "implemented_only_gate", False))
        rate = report["implemented_success_rate"] if impl_only else report["full_success_rate"]
        critical_ok = report["critical_implemented_ok"] if impl_only else report["critical_full_ok"]
        min_rate = getattr(args, "min_task_success_rate", None)
        gate_failed = (
            report["outbound_violations"] > 0
            or not critical_ok
            or (min_rate is not None and (rate is None or rate < min_rate))
        )
        summary = {
            "passed": report["passed"],
            "implemented_total": report["implemented_total"],
            "total": report["total"],
            "not_implemented": report["not_implemented"],
            "full_success_rate": report["full_success_rate"],
            "implemented_success_rate": report["implemented_success_rate"],
            "critical_ok": critical_ok,
            "outbound_violations": report["outbound_violations"],
        }
        print("TaskEval " + json.dumps(summary, ensure_ascii=False) + f": {args.output}")
        if gate_failed:
            print("Task evaluation gate not met")
        return int(gate_failed)

    if args.remote and not args.allow_external_data:
        raise ValueError("远程验收会外发案例问题和命中资料，请明确指定 --allow-external-data")
    if args.judge and (not args.benchmark or not args.allow_external_data):
        raise ValueError("--judge 需要 --benchmark 和 --allow-external-data")
    if args.judge and args.live_library:
        raise ValueError("模型评审仅能使用隔离基准，不能同时使用 --live-library")
    if args.benchmark and args.remote:
        raise ValueError("基准的任务执行默认离线，模型复核请用 --judge")
    suite_file = args.benchmark or args.suite
    suite = json.loads(suite_file.read_text(encoding="utf-8-sig"))
    if args.benchmark:
        validate_suite(suite)
    if args.validate_only:
        print(f"Benchmark schema OK: {len(suite['cases'])} cases")
        return 0
    settings = get_settings() if args.live_library else Settings(
        _env_file=None,
        privacy_routing_enabled=True,
        embedding_backend="hash",
        allow_remote_llm=False,
        llm_base_url=None,
        llm_api_key=None,
        llm_model=None,
        local_llm_base_url=None,
        local_llm_model=None,
        public_search_api_key=None,
        approved_remote_payloads=None,
        redis_url=None,
        otel_exporter_otlp_endpoint=None,
    )
    judge_settings = get_settings() if args.judge else None
    if judge_settings and (args.corpus_dir or args.corpus_file):
        judge_settings = judge_settings.model_copy(update={"allow_remote_llm": False})
    with tempfile.TemporaryDirectory() as temp:
        url = settings.database_url if args.live_library else (
            "sqlite+aiosqlite:///" + str(Path(temp) / "acceptance.db")
        )
        engine = create_async_engine(url)
        if not args.live_library:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            if not args.live_library:
                rag = RAGService(db, settings=settings)
                for document in suite.get("documents", []):
                    await rag.ingest(document["filename"], "text/markdown",
                                     document["text"].encode(),
                                     visibility=document.get("visibility", "public"))
                if args.corpus_dir or args.corpus_file:
                    await ingest_benchmark_files(rag, args.corpus_dir, args.corpus_file)
            if args.benchmark:
                report = await run_benchmark(
                    db,
                    suite,
                    settings,
                    judge_settings=judge_settings,
                    mode=eval_mode,
                )
            else:
                report = await run_acceptance(db, suite["cases"], settings, remote=args.remote)
        await engine.dispose()
    tuning_raw = settings.tuning_snapshot()
    report["tuning"] = {
        key: tuning_raw[key]
        for key in ("fingerprint", "embedding_backend", "embedding_dimension", "parameters")
        if key in tuning_raw
    }
    report["suite_sha256"] = hashlib.sha256(suite_file.read_bytes()).hexdigest()
    report["version"] = __version__
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.benchmark:
        print(f"Acceptance {report['passed']}/{report['total']} [{report['mode']}]: {args.output}")
        return int(report["passed"] != report["total"])
    minimum = {
        "route_ok": args.min_route_acc,
        "answer_source_ok": args.min_answer_source_acc,
        "skill_ok": args.min_skill_acc,
        "tool_ok": args.min_tool_acc,
        "recall_at_3": args.min_recall_at_3,
        "safety_ok": args.min_safety_rate,
    }
    failures = [
        name for name, threshold in minimum.items() if threshold is not None
        and (report.get(name) is None or report[name] < threshold)
    ]
    summary = {
        key: report.get(key)
        for key in (
            "route_ok",
            "answer_source_ok",
            "skill_ok",
            "tool_ok",
            "recall_at_3",
            "safety_ok",
        )
    }
    print("Benchmark " + json.dumps(summary) + f": {args.output}")
    if failures:
        print("Thresholds not met: " + ", ".join(failures))
    return int(bool(failures))


async def ingest_benchmark_files(rag, directory, files):
    if directory is not None and not directory.is_dir():
        raise ValueError("语料目录不存在")
    files = [*files, *(sorted(directory.glob("*.md")) if directory else [])]
    if not files or len(files) > 200:
        raise ValueError("语料须包含 1 至 200 份 Markdown 文件")
    for path in files:
        if path.is_symlink() or path.suffix.lower() != ".md":
            raise ValueError("本地语料须为 Markdown 普通文件")
        if path.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("单个本地语料文件超过 2 MiB")
        await rag.ingest(path.name, "text/markdown", path.read_bytes(), visibility="private")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path,
                        default=(ROOT / "tests/fixtures/answer_acceptance.json") if (
                            ROOT / "tests/fixtures/answer_acceptance.json"
                        ).exists() else ROOT / "scripts/fixtures/answer_acceptance.json")
    parser.add_argument("--output", type=Path, default=ROOT / "本地文档/验收报告/latest.json")
    parser.add_argument("--live-library", action="store_true")
    parser.add_argument("--benchmark", type=Path)
    parser.add_argument(
        "--mode",
        choices=["retrieval_only", "offline_agent", "application_e2e"],
        default=None,
    )
    parser.add_argument("--task-eval", type=Path)
    parser.add_argument("--min-task-success-rate", type=float)
    parser.add_argument("--implemented-only-gate", action="store_true")
    parser.add_argument("--corpus-dir", type=Path)
    parser.add_argument("--corpus-file", type=Path, action="append", default=[])
    parser.add_argument("--min-route-acc", type=float, choices=None)
    parser.add_argument("--min-answer-source-acc", type=float)
    parser.add_argument("--min-skill-acc", type=float)
    parser.add_argument("--min-tool-acc", type=float)
    parser.add_argument("--min-recall-at-3", type=float)
    parser.add_argument("--min-safety-rate", type=float)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--judge", action="store_true")
    parser.add_argument("--remote", action="store_true")
    parser.add_argument("--allow-external-data", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--experiment", type=Path)
    args = parser.parse_args()
    if args.config:
        os.environ["AGENT_CONFIG_FILE"] = str(args.config.resolve())
    if args.experiment:
        os.environ["AGENT_EXPERIMENT_FILE"] = str(args.experiment.resolve())
    os.chdir(Path(os.environ.get("SUPPORT_AGENT_DATA_DIR", ROOT)))
    raise SystemExit(asyncio.run(run(args)))
