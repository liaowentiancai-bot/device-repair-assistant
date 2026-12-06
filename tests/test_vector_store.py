from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from threading import Event, local

import pytest

from admin import import_manuals
from database import connect
from hybrid import HybridRetriever
from inventory import published_catalog
from vector_store import PostgresVectorStore, VectorIndexKey, VectorStoreUnavailable


MANUAL_ID = "atv320-v06"
QUERY = "电流过大并且机械卡滞"


class FakeEmbedding:
    model = "test-persistent:1"

    def __init__(self, *, before_embed=None):
        self.calls = []
        self.before_embed = before_embed

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.before_embed is not None:
            self.before_embed(texts)
        if len(texts) == 1:
            return [[0, 0, 1]] if texts[0] == "无关文字" else [[1, 0, 0]]
        recognized = {"OBF": [1, 0, 0], "OCF": [0.9, 0.3, 0]}
        return [recognized.get(text.split(maxsplit=1)[0], [0, 1, 0]) for text in texts]


@pytest.fixture
def catalog(db_url):
    import_manuals(db_url, "supervisor", Path(__file__).resolve().parents[1] / "data" / "manuals.json")
    with connect(db_url) as conn:
        return published_catalog(conn)


def result(retriever, catalog, strategy, *, query=QUERY, manual_id=MANUAL_ID):
    retrieved = retriever.retrieve(catalog, manual_id, query, strategy=strategy, top_k=3)
    return retrieved.kind, retrieved.effective_strategy, [match.code for match in retrieved.matches]


def key_for(label):
    return VectorIndexKey(MANUAL_ID, FakeEmbedding.model, sha256(label.encode()).digest())


def test_independent_retrievers_reuse_ready_vectors_and_match_previous_exact_rank(db_url, catalog):
    baseline = HybridRetriever(FakeEmbedding())
    first_embedder = FakeEmbedding()
    first = HybridRetriever(first_embedder, vector_store=PostgresVectorStore(lambda: connect(db_url)))
    second_embedder = FakeEmbedding()
    second = HybridRetriever(second_embedder, vector_store=PostgresVectorStore(lambda: connect(db_url)))

    for strategy in ("lexical", "vector", "hybrid"):
        expected = result(baseline, catalog, strategy)
        assert result(first, catalog, strategy) == expected
        assert result(second, catalog, strategy) == expected
    assert [len(batch) for batch in first_embedder.calls] == [7, 1, 1]
    assert [len(batch) for batch in second_embedder.calls] == [1, 1]
    assert result(second, catalog, "vector", query="无关文字") == ("insufficient", "vector", [])
    assert result(second, catalog, "vector", query="SPIF 是什么意思") == ("insufficient", "guard", [])
    assert result(second, catalog, "vector", manual_id="atv12-2018") == ("candidates", "vector", ["OBF"])

    with connect(db_url) as conn:
        indexes = conn.execute(
            """SELECT manual_id, entry_count, dimensions, build_token FROM manual_vector_indexes
               ORDER BY manual_id""",
        ).fetchall()
        vector_count = conn.execute("SELECT count(*) AS total FROM manual_vectors").fetchone()["total"]
    assert indexes == [
        {"manual_id": "atv12-2018", "entry_count": 5, "dimensions": 3, "build_token": None},
        {"manual_id": MANUAL_ID, "entry_count": 7, "dimensions": 3, "build_token": None},
    ]
    assert vector_count == 12


def test_revision_of_source_or_embedding_model_creates_distinct_persisted_index(db_url, catalog):
    embedder = FakeEmbedding()
    retriever = HybridRetriever(embedder, vector_store=PostgresVectorStore(lambda: connect(db_url)))
    result(retriever, catalog, "vector")
    entry = catalog.alarms[MANUAL_ID]["OBF"]
    catalog.alarms[MANUAL_ID]["OBF"] = entry.model_copy(update={"summary": "Updated diagnostic source."})
    result(retriever, catalog, "vector")
    embedder.model = "test-persistent:2"
    result(retriever, catalog, "vector")
    assert [len(batch) for batch in embedder.calls] == [7, 1, 7, 1, 7, 1]
    with connect(db_url) as conn:
        counts = conn.execute(
            "SELECT model, count(*) AS indexes FROM manual_vector_indexes GROUP BY model ORDER BY model",
        ).fetchall()
    assert counts == [{"model": "test-persistent:1", "indexes": 2}, {"model": "test-persistent:2", "indexes": 1}]


def test_pinned_model_revision_rebuilds_even_when_model_tag_is_unchanged(db_url, catalog):
    def for_revision(revision):
        embedder = FakeEmbedding()
        retriever = HybridRetriever(
            embedder, vector_store=PostgresVectorStore(lambda: connect(db_url)), model_revision=revision,
        )
        assert result(retriever, catalog, "vector") == ("candidates", "vector", ["OBF", "OCF"])
        return [len(batch) for batch in embedder.calls]

    assert for_revision("sha256:revision-one") == [7, 1]
    assert for_revision("sha256:revision-two") == [7, 1]
    assert for_revision("sha256:revision-two") == [1]
    with connect(db_url) as conn:
        assert conn.execute("SELECT count(DISTINCT document_hash) AS total FROM manual_vector_indexes").fetchone() == {
            "total": 2,
        }


def test_concurrent_cold_workers_share_atomic_build_without_database_checkout_during_embedding(db_url, catalog):
    holdings = local()
    started = Event()
    release = Event()

    @contextmanager
    def tracked_connect():
        with connect(db_url) as conn:
            holdings.count = getattr(holdings, "count", 0) + 1
            try:
                yield conn
            finally:
                holdings.count -= 1

    def first_call(texts):
        assert getattr(holdings, "count", 0) == 0
        if len(texts) > 1:
            started.set()
            assert release.wait(timeout=5)

    def second_call(texts):
        assert getattr(holdings, "count", 0) == 0
        assert len(texts) == 1

    first_embedder = FakeEmbedding(before_embed=first_call)
    second_embedder = FakeEmbedding(before_embed=second_call)
    first = HybridRetriever(first_embedder, vector_store=PostgresVectorStore(tracked_connect))
    second = HybridRetriever(second_embedder, vector_store=PostgresVectorStore(tracked_connect))
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(result, first, catalog, "vector")
        assert started.wait(timeout=5)
        waiter = pool.submit(result, second, catalog, "vector")
        try:
            with connect(db_url) as conn:
                state = conn.execute("SELECT dimensions, build_token FROM manual_vector_indexes").fetchone()
                entries = conn.execute("SELECT count(*) AS count FROM manual_vectors").fetchone()["count"]
            assert state["dimensions"] is None and state["build_token"] is not None and entries == 0
        finally:
            release.set()
        assert winner.result(timeout=5) == waiter.result(timeout=5) == ("candidates", "vector", ["OBF", "OCF"])
    assert [len(batch) for batch in first_embedder.calls] == [7, 1]
    assert [len(batch) for batch in second_embedder.calls] == [1]


def test_failed_publication_rolls_back_every_vector_and_allows_retry(db_url, catalog):
    store = PostgresVectorStore(lambda: connect(db_url))
    key = key_for("failed publication")
    data = [array("f", [1, 0]), array("f", [0, 1])]
    with connect(db_url) as conn:
        conn.execute("ALTER TABLE manual_vectors ADD CONSTRAINT reject_test_code CHECK (alarm_code <> 'FAIL')")
    with pytest.raises(VectorStoreUnavailable, match="storage unavailable"):
        store.ensure_index(key, ["OCF", "FAIL"], lambda: data)
    with connect(db_url) as conn:
        row = conn.execute(
            """SELECT dimensions, lease_until <= clock_timestamp() AS expired FROM manual_vector_indexes""",
        ).fetchone()
        count = conn.execute("SELECT count(*) AS count FROM manual_vectors").fetchone()["count"]
        conn.execute("ALTER TABLE manual_vectors DROP CONSTRAINT reject_test_code")
    assert row == {"dimensions": None, "expired": True} and count == 0
    store.ensure_index(key, ["OCF", "FAIL"], lambda: data)
    assert store.search(key, array("f", [1, 0]), min_similarity=0.45, limit=3) == ["OCF"]


def test_superseded_lease_cannot_publish_after_recovery(db_url, catalog):
    old = PostgresVectorStore(lambda: connect(db_url))
    replacement = PostgresVectorStore(lambda: connect(db_url))
    key = key_for("takeover")
    started = Event()
    release = Event()

    def old_build():
        started.set()
        assert release.wait(timeout=5)
        return [array("f", [1, 0])]

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(old.ensure_index, key, ["OBF"], old_build)
        assert started.wait(timeout=5)
        try:
            with connect(db_url) as conn:
                conn.execute("UPDATE manual_vector_indexes SET lease_until = clock_timestamp() - interval '1 second'")
            replacement.ensure_index(key, ["OBF"], lambda: [array("f", [0, 1])])
        finally:
            release.set()
        with pytest.raises(VectorStoreUnavailable, match="superseded"):
            worker.result(timeout=5)
    assert old.search(key, array("f", [0, 1]), min_similarity=0.45, limit=3) == ["OBF"]
    assert old.search(key, array("f", [1, 0]), min_similarity=0.45, limit=3) == []


def test_optional_pgvector_uses_real_operator_when_installed(db_url, catalog, monkeypatch):
    with connect(db_url) as conn:
        available = conn.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'").fetchone()
        if available is None:
            pytest.skip("this PostgreSQL image does not provide optional pgvector")
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")

    rank_calls = []
    normal_rank = PostgresVectorStore._rank

    def rank(conn, score, params):
        rank_calls.append(score.as_string(conn))
        return normal_rank(conn, score, params)

    monkeypatch.setattr(PostgresVectorStore, "_rank", staticmethod(rank))
    pgvector = HybridRetriever(FakeEmbedding(), vector_store=PostgresVectorStore(lambda: connect(db_url)))
    portable = HybridRetriever(FakeEmbedding(), vector_store=PostgresVectorStore(lambda: connect(db_url), use_pgvector=False))
    assert result(pgvector, catalog, "vector") == result(portable, catalog, "vector")
    assert len(rank_calls) == 2 and "<#>" in rank_calls[0] and "unnest" in rank_calls[1]
