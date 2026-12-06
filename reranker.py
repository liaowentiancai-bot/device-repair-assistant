"""Bounded, offline cross-encoder inference on a verified multilingual model."""

import hashlib
import logging
import math
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Literal, Protocol


MODEL_ID = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1@1427fd6 (ONNX AVX2 Q8)"
MODEL_ARTIFACTS = {
    "tokenizer.json": "62c24cdc13d4c9952d63718d6c9fa4c287974249e16b7ade6d5a85e7bbb75626",
    "model_quint8_avx2.onnx": "6c2513767fb63d008a4377bef7a7a3555433d9436342bb53e35a3a72ffc52d4b",
}
MAX_CANDIDATES = 10
MAX_QUERY_CHARS = 1000
MAX_PASSAGE_CHARS = 4000
MAX_TOKENS = 256
_RETRY_LOADING_SECONDS = 15
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RerankTrace:
    status: Literal["disabled", "applied", "skipped", "fallback"]
    reason: str | None = None
    model: str | None = None
    latency_ms: float | None = None
    candidate_codes: tuple[str, ...] = ()


class RerankerUnavailable(Exception):
    def __init__(self, reason: str = "reranker_unavailable") -> None:
        super().__init__(reason)
        self.reason = reason


class Reranker(Protocol):
    @property
    def model(self) -> str: ...

    def score(self, query: str, passages: list[str]) -> list[float]: ...


class LocalCrossEncoder:
    """Load only the pinned tokenizer and quantized CPU model from a local directory."""

    model = MODEL_ID

    def __init__(self, directory: Path | str, *, threads: int = 4) -> None:
        if type(threads) is not int or not 1 <= threads <= 8:
            raise ValueError("Cross-encoder threads must be between 1 and 8")
        self.directory = Path(directory)
        self.threads = threads
        self._gate = Lock()
        self._tokenizer = None
        self._session = None
        self._np = None
        self._load_retry_at = 0.0
        self._load_failure: str | None = None

    def _verified_artifact(self, filename: str) -> Path:
        path = self.directory / filename
        try:
            with path.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            raise RerankerUnavailable("reranker_artifact_missing") from None
        if actual != MODEL_ARTIFACTS[filename]:
            raise RerankerUnavailable("reranker_artifact_mismatch")
        return path

    def _load(self) -> None:
        if self._session is not None:
            return
        if monotonic() < self._load_retry_at:
            raise RerankerUnavailable(self._load_failure or "reranker_unavailable")
        try:
            import numpy as np
            import onnxruntime
            from tokenizers import Tokenizer

            tokenizer = Tokenizer.from_file(str(self._verified_artifact("tokenizer.json")))
            pad = tokenizer.token_to_id("<pad>")
            if pad is None:
                raise RerankerUnavailable("reranker_artifact_mismatch")
            tokenizer.enable_padding(pad_id=pad, pad_token="<pad>")
            tokenizer.enable_truncation(max_length=MAX_TOKENS)
            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = self.threads
            options.inter_op_num_threads = 1
            session = onnxruntime.InferenceSession(
                str(self._verified_artifact("model_quint8_avx2.onnx")),
                sess_options=options, providers=["CPUExecutionProvider"],
            )
        except ImportError:
            self._load_failure = "reranker_runtime_missing"
        except RerankerUnavailable as error:
            self._load_failure = error.reason
        except Exception as error:
            logger.warning("Cross-encoder startup failed (%s).", type(error).__name__)
            self._load_failure = "reranker_unavailable"
        else:
            self._tokenizer, self._session, self._np = tokenizer, session, np
            return
        self._load_retry_at = monotonic() + _RETRY_LOADING_SECONDS
        raise RerankerUnavailable(self._load_failure)

    def score(self, query: str, passages: list[str]) -> list[float]:
        if (
            not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS
            or not isinstance(passages, list) or not 1 <= len(passages) <= MAX_CANDIDATES
            or any(not isinstance(text, str) or not text.strip() or len(text) > MAX_PASSAGE_CHARS for text in passages)
        ):
            raise RerankerUnavailable("reranker_invalid_input")
        if not self._gate.acquire(blocking=False):
            raise RerankerUnavailable("reranker_busy")
        try:
            self._load()
            normalized = unicodedata.normalize("NFKC", query).strip()
            encodings = self._tokenizer.encode_batch([(normalized, text) for text in passages])
            values = {"input_ids": [], "attention_mask": [], "token_type_ids": []}
            for entry in encodings:
                values["input_ids"].append(entry.ids)
                values["attention_mask"].append(entry.attention_mask)
                values["token_type_ids"].append(entry.type_ids)
            inputs = {
                item.name: self._np.asarray(values[item.name], dtype=self._np.int64)
                for item in self._session.get_inputs()
            }
            logits = self._session.run(None, inputs)[0]
            scores = logits.reshape(-1).tolist()
            if len(scores) != len(passages) or any(not math.isfinite(value) for value in scores):
                raise RerankerUnavailable("reranker_invalid_scores")
            return scores
        except RerankerUnavailable:
            raise
        except Exception as error:
            logger.warning("Cross-encoder inference failed (%s).", type(error).__name__)
            raise RerankerUnavailable() from None
        finally:
            self._gate.release()
