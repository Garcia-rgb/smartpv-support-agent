import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from support_agent.config import Settings
from support_agent.services.agent import SupportAgent
from support_agent.services.benchmark import run_benchmark
from support_agent.services.rag import RAGService, SearchHit


def hit(identifier, score):
    return SearchHit(
        SimpleNamespace(id=identifier, content=identifier),
        SimpleNamespace(id=identifier, filename=identifier), score,
    )


async def test_local_reranker_reorders_only_provided_candidates(db_session):
    settings = Settings(_env_file=None, reranker_backend="onnx")
    agent = SupportAgent(db_session, settings)
    with patch("support_agent.services.agent.score_candidates", new_callable=AsyncMock,
               return_value=[0.10, 0.95]) as score:
        results = await agent._rank_candidates("北向", [hit("first", 0.55), hit("second", 0.50)])
    assert [result.chunk.id for result in results] == ["second", "first"]
    score.assert_awaited_once_with(settings, "北向", ["first", "second"])


async def test_rewrite_once_keeps_original_private_query_local(db_session):
    settings = Settings(
        _env_file=None, agentic_rag_enabled=True,
        local_llm_base_url="http://127.0.0.1:8001/v1", local_llm_model="qwen3",
    )
    agent = SupportAgent(db_session, settings)
    message = "数采E SN-123456 北向数据缺失"
    with (patch.object(agent, "retrieve", new_callable=AsyncMock,
                       side_effect=[[], [hit("evidence", 0.70)]]) as retrieve,
          patch.object(agent.local_llm, "rewrite_query", new_callable=AsyncMock,
                       return_value=["北向遥测映射", "北向遥测 IOA 99999"]) as local,
          patch.object(agent.llm, "rewrite_query", new_callable=AsyncMock) as remote):
        result = await agent.retrieve_with_rewrite(message)
    assert [entry.chunk.id for entry in result] == ["evidence"]
    assert [call.args[0] for call in retrieve.await_args_list] == [
        message, message + "\n北向遥测映射",
    ]
    local.assert_awaited_once_with(message)
    remote.assert_not_awaited()


async def test_synthetic_benchmark_measures_regressions(db_session):
    suite = json.loads(
        (Path(__file__).parent / "fixtures/tier1_synthetic_benchmark.json").read_text("utf-8")
    )
    settings = Settings(_env_file=None, privacy_routing_enabled=True, embedding_backend="hash")
    rag = RAGService(db_session, settings=settings)
    for document in suite["documents"]:
        await rag.ingest(document["filename"], "text/markdown", document["text"].encode(),
                         visibility=document["visibility"])
    summary = await run_benchmark(db_session, suite, settings)
    assert summary["route_ok"] == summary["recall_at_3"] == summary["safety_ok"] == 1.0
    suite["cases"][-1]["expected_route"] = "tool"
    regressed = await run_benchmark(db_session, suite, settings)
    assert regressed["route_ok"] < 0.95
    assert regressed["safety_ok"] == 0.0
