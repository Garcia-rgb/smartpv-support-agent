"""Reproducible synthetic RAG benchmark separating tokenization and result caches."""

import argparse
import asyncio
import json
import platform
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SYNTHETIC_TOPICS = (
    (
        "oam_serial_rs485",
        "数采E串口接线与RS485终端电阻说明",
        "SmartLogger E 南向串口支持 RS485，波特率 9600，终端电阻 120 欧姆，"
        "主站下发 IEC104 遥调命令前需确认写点权限与逆变器地址。",
    ),
    (
        "inverter_comm_fault",
        "逆变器 SUN2000-100KTL-M1 并网自检告警排查",
        "SUN2000-100KTL-M1 出现通信中断或红灯闪烁时，"
        "先检查交流侧电压、直流输入绝缘阻抗及 RS485 线序 A/B 是否接反。",
    ),
    (
        "iec104_telemetry_quality",
        "IEC104 主站遥测置 0 与品质位异常排查",
        "主站 IEC104 收到的遥测数值置 0 或带有无效品质位时，"
        "核对网关侧点表倍率、字序、字节序以及下行轮询周期，不建议盲目复位设备。",
    ),
    (
        "north_point_mapping",
        "北向调度点表与南向设备点位映射说明",
        "北向四遥点表需区分遥信、遥测、遥控、遥调类型，"
        "遥信对应单点/双点，遥调对应 C_SE_NC 或 C_SE_NB，禁止将只读遥测绑到控制点。",
    ),
    (
        "storage_meter_dtsu666",
        "户用与工商业储能并离网切换策略说明",
        "并离网切换超时时先检查防逆流电表通讯与 DTSU666-H 相序是否正确，"
        "确认电表地址 11 与采集器端口绑定无冲突。",
    ),
)

BENCH_QUERIES = (
    # (query_id, query_text, acceptable_topic_ids, legacy_filename_keyword)
    ("Q1", "数采E RS485 波特率是多少", {"oam_serial_rs485"}, "数采E串口"),
    ("Q2", "SUN2000-100KTL-M1 通信中断怎么排查", {"inverter_comm_fault"}, "逆变器"),
    ("Q3", "IEC104 遥测置 0 无效品质位怎么处理", {"iec104_telemetry_quality"}, "IEC104"),
    ("Q4", "北向调度点表 遥调 C_SE_NC 怎么映射", {"north_point_mapping"}, "北向调度"),
    ("Q5", "DTSU666-H 电表相序错误怎么查", {"storage_meter_dtsu666"}, "DTSU666"),
    (
        "Q6",
        "数采E 主站下发遥调逆变器没动如何排查",
        {"oam_serial_rs485", "north_point_mapping"},
        "IEC104",
    ),
)


def score_retrieval_hits(
    hit_doc_ids: list[str],
    doc_topics: dict[str, str],
    acceptable_topics: set[str],
) -> tuple[bool, bool]:
    """Score top-3 recall and top-1 match purely by pre-assigned document topic ID."""
    if not acceptable_topics:
        return False, False
    top3_topics = [doc_topics.get(doc_id) for doc_id in hit_doc_ids[:3]]
    recall_at_3 = any(topic in acceptable_topics for topic in top3_topics)
    top_1 = bool(top3_topics) and top3_topics[0] in acceptable_topics
    return recall_at_3, top_1


def percentile95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(0.95 * (len(ordered) - 1))))
    return round(ordered[idx], 2)


async def run_synthetic_benchmark(chunk_target: int = 245, rounds: int = 5) -> dict:
    from support_agent.desktop_runtime import prefer_python_sqlalchemy

    prefer_python_sqlalchemy()
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from support_agent.config import Settings
    from support_agent.db import Base
    from support_agent.models import DocumentAccessGrant, UserAccount
    from support_agent.services.cache import MemoryStore, RetrievalCache
    from support_agent.services.rag import RAGService, _chunk_term_counters

    settings = Settings(
        _env_file=None,
        auth_enabled=False,
        allow_remote_llm=False,
        embedding_backend="hash",
        knowledge_access_enabled=True,
        reranker_backend="none",
        agentic_rag_enabled=False,
        chunk_size=180,
        chunk_overlap=20,
    )
    queries = BENCH_QUERIES * rounds

    with tempfile.TemporaryDirectory() as temp:
        engine = create_async_engine("sqlite+aiosqlite:///" + str(Path(temp) / "rag_bench.db"))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as db:
                admin = UserAccount(
                    id="bench-admin", username="bench_admin", password_hash="x", role="admin"
                )
                user_a = UserAccount(
                    id="bench-ua", username="bench_ua", password_hash="x", role="user"
                )
                db.add_all([admin, user_a])
                await db.commit()

                store = MemoryStore()
                cache = RetrievalCache(store)
                rag = RAGService(db, settings=settings, cache=cache, reader=admin)
                doc_topics: dict[str, str] = {}
                total_chunks = 0
                doc_idx = 0
                while total_chunks < chunk_target:
                    topic_id, title, body = SYNTHETIC_TOPICS[doc_idx % len(SYNTHETIC_TOPICS)]
                    lines = [f"# {title} 第{doc_idx + 1}分卷"]
                    for k in range(4):
                        lines.append(
                            f"## 章节 {doc_idx + 1}.{k + 1}\n"
                            f"{body} 扩展序号 DOC-{doc_idx + 1:03d}-SEC-{k + 1}。"
                        )
                    vis = "public" if doc_idx % 3 == 0 else "private"
                    doc, count, _ = await rag.ingest(
                        f"synth_{doc_idx + 1:03d}_{title[:8]}.md",
                        "text/markdown",
                        "\n\n".join(lines).encode("utf-8"),
                        visibility=vis,
                    )
                    doc_topics[doc.id] = topic_id
                    if doc_idx == 1:
                        db.add(DocumentAccessGrant(document_id=doc.id, user_id=user_a.id))
                        await db.commit()
                    total_chunks += count
                    doc_idx += 1

                # State 1: Clear both caches in same process (not OS cold-start)
                clear_both_ms: list[float] = []
                clear_both_ranks: list[list[tuple[str, float]]] = []
                details: list[dict] = []
                for idx, (qid, q, acceptable_topics, legacy_kw) in enumerate(queries):
                    await cache.invalidate()
                    _chunk_term_counters.cache_clear()
                    t0 = time.perf_counter()
                    hits = await rag.search(q)
                    dt = round((time.perf_counter() - t0) * 1000, 2)
                    clear_both_ms.append(dt)
                    top3_ids = [h.document.id for h in hits[:3]]
                    top3_names = [h.document.filename for h in hits[:3]]
                    top3_topics = [doc_topics.get(doc_id) for doc_id in top3_ids]
                    recall_at_3, top_1 = score_retrieval_hits(
                        top3_ids, doc_topics, acceptable_topics
                    )
                    legacy_recall = any(legacy_kw in name for name in top3_names)
                    legacy_top1 = bool(top3_names) and legacy_kw in top3_names[0]
                    clear_both_ranks.append(
                        [(h.document.id, round(h.score, 6)) for h in hits[:3]]
                    )
                    details.append({
                        "sample_index": idx,
                        "query_id": qid,
                        "clear_both_ms": dt,
                        "acceptable_topics": sorted(acceptable_topics),
                        "top3_topics": top3_topics,
                        "recall_at_3": recall_at_3,
                        "top_1": top_1,
                        "legacy_recall_at_3": legacy_recall,
                        "legacy_top_1": legacy_top1,
                        "top3_sources": top3_names,
                    })

                # Warm up _chunk_term_counters once, then measure State 2: terms_warm_only
                await cache.invalidate()
                await rag.search(BENCH_QUERIES[0][1])
                terms_warm_ms: list[float] = []
                ranking_identical = True
                for idx, (_qid, q, _topics, _kw) in enumerate(queries):
                    await cache.invalidate()
                    t0 = time.perf_counter()
                    hits = await rag.search(q)
                    dt = round((time.perf_counter() - t0) * 1000, 2)
                    terms_warm_ms.append(dt)
                    top3 = [(h.document.id, round(h.score, 6)) for h in hits[:3]]
                    if top3 != clear_both_ranks[idx]:
                        ranking_identical = False
                    details[idx]["terms_warm_only_ms"] = dt

                # Prime result cache for all unique queries, then measure State 3: result_warm
                for _qid, q, _topics, _kw in BENCH_QUERIES:
                    await rag.search(q)
                result_warm_ms: list[float] = []
                for idx, (_qid, q, _topics, _kw) in enumerate(queries):
                    t0 = time.perf_counter()
                    await rag.search(q)
                    dt = round((time.perf_counter() - t0) * 1000, 2)
                    result_warm_ms.append(dt)
                    details[idx]["result_warm_ms"] = dt

                n = len(details)
                return {
                    "note": (
                        "Synthetic hash-backend isolated measurement in-process; "
                        "clearing caches is not OS cold start and cannot extrapolate online QA."
                    ),
                    "cache_reset_methods": {
                        "result_cache": "await RetrievalCache.invalidate()",
                        "tokenization_cache": "_chunk_term_counters.cache_clear()",
                    },
                    "env": {
                        "python": sys.version.split()[0],
                        "machine": platform.machine(),
                        "processor": platform.processor(),
                        "backend": "hash",
                        "chunks": total_chunks,
                        "docs": doc_idx,
                        "samples": n,
                    },
                    "clear_both_caches": {
                        "p50_ms": round(statistics.median(clear_both_ms), 2),
                        "p95_ms": percentile95(clear_both_ms),
                    },
                    "terms_warm_only": {
                        "p50_ms": round(statistics.median(terms_warm_ms), 2),
                        "p95_ms": percentile95(terms_warm_ms),
                    },
                    "result_warm": {
                        "p50_ms": round(statistics.median(result_warm_ms), 2),
                        "p95_ms": percentile95(result_warm_ms),
                    },
                    "quality": {
                        "scoring": "topic_id",
                        "valid_samples": n,
                        "recall_at_3": round(sum(d["recall_at_3"] for d in details) / n, 4),
                        "top_1": round(sum(d["top_1"] for d in details) / n, 4),
                        "ranking_identical_between_cold_and_terms_warm": ranking_identical,
                    },
                    "legacy_filename_quality": {
                        "scoring": "filename_keyword",
                        "valid_samples": n,
                        "recall_at_3": round(sum(d["legacy_recall_at_3"] for d in details) / n, 4),
                        "top_1": round(sum(d["legacy_top_1"] for d in details) / n, 4),
                    },
                    "samples": details,
                }
        finally:
            await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks", type=int, default=245)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--output", type=Path, default=ROOT / ".pytest-runs/rag_bench_repro.json")
    args = parser.parse_args()
    result = asyncio.run(run_synthetic_benchmark(args.chunks, args.rounds))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        json.dumps(
            {
                "clear_both_caches": result["clear_both_caches"],
                "terms_warm_only": result["terms_warm_only"],
                "result_warm": result["result_warm"],
                "quality": result["quality"],
                "legacy_filename_quality": result["legacy_filename_quality"],
            },
            ensure_ascii=False,
        )
    )
