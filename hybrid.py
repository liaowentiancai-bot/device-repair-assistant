"""Manual-scoped vector retrieval with lexical fallback and rank fusion."""

import hashlib
import json
import math
import time
import unicodedata
from array import array
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from http.client import HTTPException
from threading import Lock
from typing import Literal, Protocol
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from catalog import AlarmMatch, Catalog
from ollama_transport import local_endpoint
from reranker import MAX_CANDIDATES, Reranker, RerankerUnavailable, RerankTrace
from retrieval import TERMS, Retrieval, resolve
from vector_store import VectorIndexKey, VectorStore, VectorStoreUnavailable


DEFAULT_MODEL = "qwen3-embedding:0.6b"
Strategy = Literal["lexical", "vector", "hybrid"]
EffectiveStrategy = Literal["exact", "guard", "lexical", "vector", "hybrid"]
FallbackReason = Literal["embedding_unconfigured", "embedding_unavailable"]

_BATCH_SIZE = 32
_MAX_INPUT_CHARS = 4000
_MAX_DIMENSIONS = 4096
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_DOCUMENTS = 500
_CACHE_SIZE = 8
_INDEX_BUDGET_SECONDS = 30
_RRF_CONSTANT = 60
_QWEN_QUERY_INSTRUCTION = "Retrieve industrial equipment alarm entries that explain the described symptom."


class EmbeddingUnavailable(Exception):
    pass


class EmbeddingModel(Protocol):
    @property
    def model(self) -> str: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...


@dataclass(frozen=True)
class RetrievalResult:
    kind: Literal["exact", "candidates", "insufficient", "clarify"]
    matches: list[AlarmMatch]
    reason: str
    effective_strategy: EffectiveStrategy
    fallback_reason: FallbackReason | None = None
    rerank: RerankTrace | None = None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _vector_rows(raw, expected_count: int) -> list[list[float]]:
    if not isinstance(raw, list) or len(raw) != expected_count:
        raise EmbeddingUnavailable("unexpected embedding count")
    dimensions = len(raw[0]) if raw and isinstance(raw[0], list) else 0
    if not 1 <= dimensions <= _MAX_DIMENSIONS:
        raise EmbeddingUnavailable("unexpected embedding dimensions")
    try:
        for row in raw:
            if not isinstance(row, list) or len(row) != dimensions:
                raise EmbeddingUnavailable("inconsistent embedding dimensions")
            if any(type(value) not in (int, float) or not math.isfinite(value) for value in row):
                raise EmbeddingUnavailable("embedding coordinates must be finite numbers")
            if not any(row):
                raise EmbeddingUnavailable("zero-length embedding")
    except OverflowError as error:
        raise EmbeddingUnavailable("embedding coordinate overflow") from error
    return raw


@dataclass(frozen=True)
class OllamaEmbedder:
    model: str = DEFAULT_MODEL
    url: str = "http://127.0.0.1:11434"
    timeout: float = 12.0
    allow_container: bool = False

    def __post_init__(self):
        object.__setattr__(self, "url", local_endpoint(self.url, allow_container=self.allow_container))
        model = self.model.strip()
        tag = model.rsplit(":", maxsplit=1)[-1].casefold()
        if not model or len(model) > 160 or any(char.isspace() for char in model):
            raise ValueError("请输入有效的本机嵌入模型名称。")
        if tag == "cloud" or tag.endswith("-cloud"):
            raise ValueError("请使用已经下载到本机的嵌入模型。")
        if not math.isfinite(self.timeout) or not 0 < self.timeout <= 60:
            raise ValueError("嵌入模型超时必须在 0 至 60 秒之间。")
        object.__setattr__(self, "model", model)

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not isinstance(texts, list) or not 1 <= len(texts) <= _BATCH_SIZE or any(
            not isinstance(text, str) or not text.strip() or len(text) > _MAX_INPUT_CHARS for text in texts
        ):
            raise EmbeddingUnavailable("embedding input outside supported size")
        try:
            payload = json.dumps(
                {"model": self.model, "input": texts, "truncate": False, "keep_alive": "2m"},
                ensure_ascii=False,
            ).encode("utf-8")
            request = Request(
                f"{self.url}/api/embed", data=payload, headers={"Content-Type": "application/json"},
            )
            deadline = time.monotonic() + self.timeout
            opener = build_opener(ProxyHandler({}), _NoRedirect())
            with opener.open(request, timeout=self.timeout) as response:
                body = bytearray()
                while time.monotonic() < deadline:
                    chunk = response.read1(min(65_536, _MAX_RESPONSE_BYTES + 1 - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
                    if len(body) > _MAX_RESPONSE_BYTES:
                        raise EmbeddingUnavailable("embedding response exceeded size limit")
                if time.monotonic() >= deadline:
                    raise EmbeddingUnavailable("embedding response exceeded time limit")
            result = json.loads(body)
            if not isinstance(result, dict):
                raise EmbeddingUnavailable("invalid embedding response shape")
            model = result.get("model")
            if model != self.model and (":" in self.model or model != f"{self.model}:latest"):
                raise EmbeddingUnavailable("unexpected embedding model")
            return _vector_rows(result.get("embeddings"), len(texts))
        except (URLError, OSError, HTTPException, ValueError, RecursionError) as error:
            raise EmbeddingUnavailable("local embedding service unavailable") from error


def _normalized_vectors(raw, expected_count: int) -> tuple[array, ...]:
    vectors = []
    for row in _vector_rows(raw, expected_count):
        # Scale first so even finite coordinates outside ordinary model ranges cannot overflow the norm.
        scale = max(map(abs, row))
        scaled = [value / scale for value in row]
        norm = math.hypot(*scaled)
        vectors.append(array("f", (value / norm for value in scaled)))
    return tuple(vectors)


def _document_text(entry: AlarmMatch) -> str:
    heading = entry.excerpt or ""
    normalized_heading = heading.casefold()
    aliases = [alias for phrase, terms in TERMS.items() if phrase in normalized_heading for alias in terms]
    keywords = ", ".join([*entry.keywords[:10], *aliases])
    return f"{entry.code} {heading[:350]}\n{entry.summary[:2000]}\n{keywords[:1200]}".strip()


def _fused_order(lexical: list[AlarmMatch], vector: list[AlarmMatch], top_k: int) -> list[AlarmMatch]:
    lexical_rank = {entry.code: rank for rank, entry in enumerate(lexical, 1)}
    scores: dict[str, float] = {}
    entries: dict[str, AlarmMatch] = {}
    for matches in (lexical, vector):
        for rank, entry in enumerate(matches, 1):
            entries[entry.code] = entry
            scores[entry.code] = scores.get(entry.code, 0) + 1 / (_RRF_CONSTANT + rank)
    ranked = sorted(scores, key=lambda code: (-scores[code], lexical_rank.get(code, math.inf), code))
    return [entries[code] for code in ranked[:top_k]]


class HybridRetriever:
    def __init__(
        self, embedder: EmbeddingModel | None = None, *, vector_store: VectorStore | None = None,
        min_similarity: float = 0.45, model_revision: str | None = None,
        reranker: Reranker | None = None, rerank_default: bool = False,
    ):
        if not math.isfinite(min_similarity) or not 0 <= min_similarity <= 1:
            raise ValueError("min_similarity must be between 0 and 1")
        self.embedder = embedder
        self.vector_store = vector_store
        self.min_similarity = min_similarity
        self.model_revision = model_revision.strip() if model_revision else ""
        self.reranker = reranker
        self.rerank_default = rerank_default
        self._cache: OrderedDict[tuple[str, bytes], tuple[array, ...]] = OrderedDict()
        self._building: dict[tuple[str, bytes], Future[tuple[array, ...]]] = {}
        self._lock = Lock()

    @staticmethod
    def _lexical_result(
        baseline: Retrieval, top_k: int, fallback: FallbackReason | None = None, trace: RerankTrace | None = None,
    ) -> RetrievalResult:
        return RetrievalResult(baseline.kind, baseline.matches[:top_k], baseline.reason, "lexical", fallback, trace)

    def _order_hybrid(
        self, query: str, pool: list[AlarmMatch], apply: bool,
    ) -> tuple[list[AlarmMatch], RerankTrace]:
        codes = tuple(entry.code for entry in pool)
        if not apply:
            return pool, RerankTrace("disabled", candidate_codes=codes)
        if len(pool) < 2:
            reason = "single_candidate" if pool else "empty_pool"
            return pool, RerankTrace("skipped", reason, candidate_codes=codes)
        scorer = self.reranker
        if scorer is None:
            return pool, RerankTrace("fallback", "reranker_unconfigured", candidate_codes=codes)
        start = time.perf_counter()
        try:
            scores = scorer.score(query, [_document_text(entry) for entry in pool])
            if len(scores) != len(pool) or any(type(score) not in {int, float} or not math.isfinite(score) for score in scores):
                raise RerankerUnavailable("reranker_invalid_scores")
        except RerankerUnavailable as error:
            elapsed = round((time.perf_counter() - start) * 1000, 2)
            return pool, RerankTrace("fallback", error.reason, scorer.model, elapsed, codes)
        ranked = sorted(range(len(pool)), key=lambda index: -scores[index])
        elapsed = round((time.perf_counter() - start) * 1000, 2)
        return [pool[index] for index in ranked], RerankTrace("applied", None, scorer.model, elapsed, codes)

    def retrieve(
        self, catalog: Catalog, manual_id: str, query: str, *, strategy: Strategy = "hybrid", top_k: int = 3,
        rerank: bool | None = None,
    ) -> RetrievalResult:
        if strategy not in {"lexical", "vector", "hybrid"} or type(top_k) is not int or not 1 <= top_k <= 10:
            raise ValueError("use lexical, vector or hybrid strategy and top_k between 1 and 10")
        if rerank is True and strategy != "hybrid":
            raise ValueError("cross-encoder reranking requires hybrid retrieval")

        use_hybrid = strategy == "hybrid"
        apply_rerank = use_hybrid and (self.rerank_default if rerank is None else rerank)
        candidate_limit = MAX_CANDIDATES if use_hybrid else top_k
        baseline = resolve(catalog, manual_id, query, top_k=candidate_limit)
        codes = tuple(entry.code for entry in baseline.matches)
        disabled = RerankTrace("disabled", candidate_codes=codes) if use_hybrid else None
        if baseline.kind == "exact":
            trace = RerankTrace("skipped", "exact", candidate_codes=codes) if apply_rerank else disabled
            return RetrievalResult(baseline.kind, baseline.matches, baseline.reason, "exact", rerank=trace)
        if baseline.definitive:
            trace = RerankTrace("skipped", "guard", candidate_codes=codes) if apply_rerank else disabled
            return RetrievalResult(baseline.kind, baseline.matches, baseline.reason, "guard", rerank=trace)
        if strategy == "lexical":
            return self._lexical_result(baseline, top_k)
        embedder = self.embedder
        base_fallback = RerankTrace("fallback", "base_retrieval_fallback", candidate_codes=codes) if apply_rerank else disabled
        if embedder is None:
            return self._lexical_result(baseline, top_k, "embedding_unconfigured", base_fallback)

        try:
            vector = self._vector_matches(embedder, catalog, manual_id, query, candidate_limit)
        except (EmbeddingUnavailable, VectorStoreUnavailable):
            return self._lexical_result(baseline, top_k, "embedding_unavailable", base_fallback)
        trace = None
        if use_hybrid:
            pool = _fused_order(baseline.matches, vector, candidate_limit)
            ordered, trace = self._order_hybrid(query, pool, apply_rerank)
            matches = ordered[:top_k]
        else:
            matches = vector
        if not matches:
            return RetrievalResult("insufficient", [], baseline.reason or "所选手册中没有足够相关的资料。", strategy, rerank=trace)
        return RetrievalResult("candidates", matches, "", strategy, rerank=trace)

    def _vector_matches(
        self, embedder: EmbeddingModel, catalog: Catalog, manual_id: str, query: str, limit: int,
    ) -> list[AlarmMatch]:
        entries = catalog.alarms[manual_id]
        if not entries:
            return []
        if len(entries) > _MAX_DOCUMENTS:
            raise EmbeddingUnavailable("manual exceeds vector index entry limit")
        query_text = unicodedata.normalize("NFKC", query).strip()
        if embedder.model.casefold().rsplit("/", maxsplit=1)[-1].startswith("qwen3-embedding"):
            query_text = f"Instruct: {_QWEN_QUERY_INSTRUCTION}\nQuery: {query_text}"
        if not query_text.strip() or len(query_text) > _MAX_INPUT_CHARS:
            raise EmbeddingUnavailable("query outside supported embedding size")
        codes = sorted(entries)
        texts = [_document_text(entries[code]) for code in codes]
        identity = [self.model_revision, texts] if self.model_revision else texts
        encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        key = VectorIndexKey(manual_id, embedder.model, hashlib.sha256(encoded).digest())
        store = self.vector_store
        vectors = None
        if store is None:
            vectors = self._document_vectors(embedder, key, texts)
        else:
            store.ensure_index(key, codes, lambda: self._embed_documents(embedder, texts))
        (query_vector,) = _normalized_vectors(embedder.embed([query_text]), 1)
        if store is not None:
            ranked = store.search(key, query_vector, min_similarity=self.min_similarity, limit=limit)
            if any(code not in entries for code in ranked):
                raise VectorStoreUnavailable("manual vector search returned an out-of-scope alarm code")
            return [entries[code] for code in ranked]
        if len(query_vector) != len(vectors[0]):
            raise EmbeddingUnavailable("query and document embedding dimensions differ")

        scores = []
        for code, document in zip(codes, vectors, strict=True):
            cosine = math.fsum(left * right for left, right in zip(query_vector, document, strict=True))
            if cosine >= self.min_similarity:
                scores.append((cosine, code))
        scores.sort(key=lambda score: (-score[0], score[1]))
        return [entries[code] for _, code in scores[:limit]]

    @staticmethod
    def _embed_documents(embedder: EmbeddingModel, texts: list[str]) -> tuple[array, ...]:
        vectors = []
        deadline = time.monotonic() + _INDEX_BUDGET_SECONDS
        for offset in range(0, len(texts), _BATCH_SIZE):
            batch = texts[offset:offset + _BATCH_SIZE]
            vectors.extend(_normalized_vectors(embedder.embed(batch), len(batch)))
            if time.monotonic() >= deadline:
                raise EmbeddingUnavailable("manual vector index exceeded time limit")
        if any(len(vector) != len(vectors[0]) for vector in vectors[1:]):
            raise EmbeddingUnavailable("document embedding dimensions differ between batches")
        return tuple(vectors)

    def _document_vectors(
        self, embedder: EmbeddingModel, index: VectorIndexKey, texts: list[str],
    ) -> tuple[array, ...]:
        key = (index.model, index.document_hash)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return cached
            pending = self._building.get(key)
            owner = pending is None
            if owner:
                pending = self._building[key] = Future()

        if not owner:
            try:
                return pending.result(timeout=_INDEX_BUDGET_SECONDS)
            except TimeoutError as error:
                raise EmbeddingUnavailable("manual vector index is still building") from error

        try:
            indexed = self._embed_documents(embedder, texts)
            with self._lock:
                self._cache[key] = indexed
                if len(self._cache) > _CACHE_SIZE:
                    self._cache.popitem(last=False)
            pending.set_result(indexed)
            return indexed
        except Exception as error:
            pending.set_exception(error)
            raise
        finally:
            with self._lock:
                del self._building[key]
