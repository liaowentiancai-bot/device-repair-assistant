import json
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event
from urllib.request import ProxyHandler

import pytest

import hybrid
from catalog import Catalog
from hybrid import EmbeddingUnavailable, HybridRetriever, OllamaEmbedder


MANUAL_ID = "atv320-v06"
QUERY = "电流过大并且机械卡滞"


@pytest.fixture
def catalog():
    return Catalog.load(Path(__file__).resolve().parents[1] / "data" / "manuals.json")


class FakeEmbedder:
    model = "fake-embedding"

    def __init__(self):
        self.calls = []

    def embed(self, texts):
        self.calls.append(texts)
        vectors = []
        for text in texts:
            code = text.split(maxsplit=1)[0]
            vector = {"OBF": [1, 0, 0], "OCF": [0.9, 0.3, 0]}.get(code, [0, 1, 0])
            if len(texts) == 1:
                vector = [0, 0, 1] if text.startswith("无关文字") else [1, 0, 0]
            vectors.append(vector)
        return vectors


def test_exact_and_manual_scope_guards_do_not_use_embeddings(catalog):
    embedder = FakeEmbedder()
    retriever = HybridRetriever(embedder)
    exact = retriever.retrieve(catalog, MANUAL_ID, "ＯＢＦ 是什么意思？", strategy="vector")
    assert (exact.kind, exact.effective_strategy, exact.matches[0].code) == ("exact", "exact", "OBF")
    for question in ("ATV12 OBF 是什么意思？", "OCF 和 USF 表示什么？"):
        result = retriever.retrieve(catalog, MANUAL_ID, question)
        assert (result.kind, result.effective_strategy, result.matches) == ("clarify", "guard", [])
        assert result.fallback_reason is None
    other_edition = retriever.retrieve(catalog, MANUAL_ID, "SPIF 是什么意思？")
    assert (other_edition.kind, other_edition.effective_strategy, other_edition.matches) == ("insufficient", "guard", [])
    assert embedder.calls == []


def test_vector_scope_and_rrf_prioritize_agreement(catalog):
    embedder = FakeEmbedder()
    retriever = HybridRetriever(embedder)
    lexical = retriever.retrieve(catalog, MANUAL_ID, QUERY, strategy="lexical")
    assert (lexical.effective_strategy, lexical.matches[0].code) == ("lexical", "OCF")
    assert embedder.calls == []

    vector = retriever.retrieve(catalog, MANUAL_ID, QUERY, strategy="vector", top_k=2)
    assert vector.effective_strategy == "vector"
    assert [match.code for match in vector.matches] == ["OBF", "OCF"]
    assert {match.source.model for match in vector.matches} == {"ATV320"}
    assert not any(text.startswith("SPIF ") for batch in embedder.calls for text in batch)

    fused = retriever.retrieve(catalog, MANUAL_ID, QUERY, strategy="hybrid", top_k=1)
    assert (fused.effective_strategy, fused.matches[0].code) == ("hybrid", "OCF")
    assert len(fused.matches) == 1
    assert fused.fallback_reason is None


def test_distinguishes_weak_vector_match_from_backend_fallback(catalog):
    retriever = HybridRetriever(FakeEmbedder())
    empty = retriever.retrieve(catalog, MANUAL_ID, "无关文字没有实际证据", strategy="vector")
    assert (empty.kind, empty.effective_strategy, empty.fallback_reason) == ("insufficient", "vector", None)
    assert empty.matches == []

    disabled = HybridRetriever().retrieve(catalog, MANUAL_ID, QUERY)
    assert (disabled.effective_strategy, disabled.fallback_reason) == ("lexical", "embedding_unconfigured")
    assert disabled.matches[0].code == "OCF"

    class OfflineEmbedder(FakeEmbedder):
        def embed(self, texts):
            raise EmbeddingUnavailable("connection refused")

    offline = HybridRetriever(OfflineEmbedder()).retrieve(catalog, MANUAL_ID, QUERY, strategy="vector")
    assert (offline.effective_strategy, offline.fallback_reason) == ("lexical", "embedding_unavailable")
    assert offline.matches[0].code == "OCF"


def test_document_cache_follows_model_and_content_but_reads_current_source_metadata(catalog):
    embedder = FakeEmbedder()
    retriever = HybridRetriever(embedder)
    retriever.retrieve(catalog, MANUAL_ID, QUERY, strategy="vector")
    entries = catalog.alarms[MANUAL_ID]
    entry = entries["OBF"]
    changed_source = entry.source.model_copy(update={"url": "https://example.com/stored-original#page=412"})
    entries["OBF"] = entry.model_copy(update={"source": changed_source})
    result = retriever.retrieve(catalog, MANUAL_ID, QUERY, strategy="vector")
    assert result.matches[0].source.url == changed_source.url
    assert [len(batch) for batch in embedder.calls] == [7, 1, 1]

    entries["OBF"] = entry.model_copy(update={"summary": "Revised diagnostic evidence."})
    retriever.retrieve(catalog, MANUAL_ID, QUERY, strategy="vector")
    embedder.model = "different-model"
    retriever.retrieve(catalog, MANUAL_ID, QUERY, strategy="vector")
    assert [len(batch) for batch in embedder.calls] == [7, 1, 1, 7, 1, 7, 1]


def test_simultaneous_cold_queries_share_one_manual_index(catalog):
    entered = Event()
    both_ready = Barrier(2)

    class WaitingEmbedder(FakeEmbedder):
        def embed(self, texts):
            if len(texts) > 1 and not entered.wait(timeout=5):
                raise AssertionError("test failed to release cold indexing")
            return super().embed(texts)

    embedder = WaitingEmbedder()
    retriever = HybridRetriever(embedder)

    def search():
        both_ready.wait(timeout=5)
        return retriever.retrieve(catalog, MANUAL_ID, QUERY)

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(search) for _ in range(2)]
        entered.set()
        results = [call.result(timeout=5) for call in calls]
    assert all(result.effective_strategy == "hybrid" for result in results)
    assert sorted(len(batch) for batch in embedder.calls) == [1, 1, 7]


@pytest.mark.parametrize("vectors", [[[1, 0]], [[True, 0], [1, 0]], [[1, 0], [1]], [[0, 0], [1, 0]], [[float("nan")], [1]]])
def test_embed_http_validates_count_dimensions_and_coordinates(monkeypatch, vectors):
    model = OllamaEmbedder()

    class FakeOpener:
        def open(self, request, *, timeout):
            assert request.full_url == "http://127.0.0.1:11434/api/embed"
            assert timeout == 12
            assert json.loads(request.data) == {
                "model": model.model, "input": ["first", "second"], "truncate": False, "keep_alive": "2m",
            }
            return BytesIO(json.dumps({"model": model.model, "embeddings": vectors}).encode("utf-8"))

    def open_without_proxy_or_redirect(*handlers):
        proxy, redirect = handlers
        assert isinstance(proxy, ProxyHandler) and proxy.proxies == {}
        assert redirect.redirect_request(None, None, 302, None, None, "http://example.com") is None
        return FakeOpener()

    monkeypatch.setattr(hybrid, "build_opener", open_without_proxy_or_redirect)
    with pytest.raises(EmbeddingUnavailable):
        model.embed(["first", "second"])


def test_embed_configuration_requires_local_endpoint_and_bounded_inputs():
    with pytest.raises(ValueError):
        OllamaEmbedder(url="http://example.com:11434")
    with pytest.raises(ValueError):
        OllamaEmbedder(model="remote:9b-cloud")
    with pytest.raises(ValueError):
        OllamaEmbedder(timeout=float("inf"))
    with pytest.raises(EmbeddingUnavailable):
        OllamaEmbedder().embed(["a" * 4001])
    with pytest.raises(EmbeddingUnavailable):
        OllamaEmbedder().embed(["a"] * 33)
