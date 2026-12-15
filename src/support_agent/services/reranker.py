"""Local, optional cross-encoder. Only authorized candidates reach this module."""

import math
from functools import lru_cache
from pathlib import Path
from threading import Lock

from ..observability import start_span, trace_event
from .admission import RejectedBeforeProcessing, run_file_work


class OnnxCrossEncoder:
    def __init__(self, directory: Path):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        model = directory / "onnx" / "model.onnx"
        if not model.is_file():
            model = directory / "model.onnx"
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding()
        self.session = ort.InferenceSession(str(model), providers=["CPUExecutionProvider"])
        self.inputs = {item.name for item in self.session.get_inputs()}

    def score(self, question: str, documents: list[str]) -> list[float]:
        import numpy as np

        rows = self.tokenizer.encode_batch([(question, excerpt[:6000]) for excerpt in documents])
        columns = {
            "input_ids": [row.ids for row in rows],
            "attention_mask": [row.attention_mask for row in rows],
            "token_type_ids": [row.type_ids for row in rows],
        }
        raw = self.session.run(None, {
            name: np.asarray(columns[name], dtype=np.int64) for name in self.inputs
        })[0]
        if raw.size != len(rows) or not np.isfinite(raw).all():
            raise ValueError("Expected one finite cross-encoder logit per passage")
        return [1 / (1 + math.exp(-max(-60, min(60, float(logit))))) for logit in raw.flat]


_load_lock = Lock()


@lru_cache(maxsize=2)
def _load(directory: Path) -> OnnxCrossEncoder:
    return OnnxCrossEncoder(directory)


def _score(directory: Path, question: str, documents: list[str]) -> list[float]:
    with _load_lock:
        backend = _load(directory)
    return backend.score(question, documents)


async def score_candidates(settings, question: str, documents: list[str]) -> list[float] | None:
    if settings.reranker_backend != "onnx" or not documents:
        return None
    try:
        if settings.reranker_model_path is None:
            raise ValueError("Missing local reranker directory")
        with start_span("smartpv.rag.rerank", backend="onnx", candidates=len(documents)):
            return await run_file_work(
                "reranker", 1, _score, settings.reranker_model_path.resolve(), question, documents,
            )
    except RejectedBeforeProcessing:
        trace_event("rerank_fallback", error_kind="busy")
    except Exception as exc:
        trace_event("rerank_fallback", error_kind=type(exc).__name__)
    return None
