from pathlib import Path

import pytest

from catalog import Catalog
from eval.run import run_rerank_ab
from hybrid import HybridRetriever
from reranker import LocalCrossEncoder, RerankerUnavailable


ROOT = Path(__file__).resolve().parents[1]
MANUAL = "atv320-v06"
QUERY = "电流过大并且机械卡滞"


@pytest.fixture
def candidates(monkeypatch):
    catalog = Catalog.load(ROOT / "data" / "manuals.json")
    entries = catalog.alarms[MANUAL]
    monkeypatch.setattr(
        HybridRetriever, "_vector_matches",
        lambda self, backend, source, manual, query, limit: [entries["OBF"], entries["OCF"]],
    )
    return catalog


class Scorer:
    model = "unit-cross-encoder"

    def __init__(self, result=None):
        self.calls = []
        self.result = result

    def score(self, query, passages):
        self.calls.append((query, passages))
        if isinstance(self.result, Exception):
            raise self.result
        if self.result is not None:
            return self.result
        return [float(text.startswith("OBF ")) for text in passages]


def test_rerank_only_changes_order_with_identical_pool(candidates):
    scorer = Scorer()
    retriever = HybridRetriever(object(), reranker=scorer, rerank_default=True)
    baseline = retriever.retrieve(candidates, MANUAL, QUERY, top_k=1, rerank=False)
    actual = retriever.retrieve(candidates, MANUAL, QUERY, top_k=1)
    assert baseline.rerank.status == "disabled"
    assert actual.rerank.status == "applied"
    assert actual.rerank.candidate_codes == baseline.rerank.candidate_codes == ("OCF", "OBF")
    assert [entry.code for entry in baseline.matches] == ["OCF"]
    assert [entry.code for entry in actual.matches] == ["OBF"]
    assert len(scorer.calls) == 1
    assert scorer.calls[0][0] == QUERY
    assert all(entry.source.model == "ATV320" for entry in actual.matches)


def test_deterministic_shortcuts_and_other_strategies_bypass_reranker(candidates):
    scorer = Scorer()
    ret = HybridRetriever(object(), reranker=scorer, rerank_default=True)
    assert ret.retrieve(candidates, MANUAL, "ＯＢＦ", rerank=True).rerank.reason == "exact"
    assert ret.retrieve(candidates, MANUAL, "ATV12 OBF", rerank=True).rerank.reason == "guard"
    assert ret.retrieve(candidates, MANUAL, QUERY, strategy="lexical").rerank is None
    assert ret.retrieve(candidates, MANUAL, QUERY, strategy="vector").rerank is None
    with pytest.raises(ValueError, match="requires hybrid"):
        ret.retrieve(candidates, MANUAL, QUERY, strategy="lexical", rerank=True)
    assert not scorer.calls


@pytest.mark.parametrize(
    ("scores", "reason"),
    [
        ([float("nan"), 0.0], "reranker_invalid_scores"),
        ([0.0], "reranker_invalid_scores"),
        (RerankerUnavailable("reranker_busy"), "reranker_busy"),
    ],
)
def test_bad_scores_or_unavailable_model_keep_rrf_order(candidates, scores, reason):
    ret = HybridRetriever(object(), reranker=Scorer(scores))
    baseline = ret.retrieve(candidates, MANUAL, QUERY, rerank=False)
    actual = ret.retrieve(candidates, MANUAL, QUERY, rerank=True)
    assert actual.matches == baseline.matches
    assert actual.effective_strategy == "hybrid"
    assert actual.fallback_reason is None
    assert actual.rerank.status == "fallback"
    assert actual.rerank.reason == reason


def test_missing_local_model_files_do_not_trigger_download(tmp_path):
    model = LocalCrossEncoder(tmp_path)
    with pytest.raises(RerankerUnavailable) as error:
        model.score("供电偏低", ["Low voltage", "Air filter blocked"])
    assert error.value.reason in {"reranker_artifact_missing", "reranker_runtime_missing"}
    assert not list(tmp_path.iterdir())


def test_eval_ab_rejects_candidate_drift_and_excludes_shortcuts_from_eligible():
    dataset = {
        "manuals": {
            "test": {"id": "unit", "model": "Unit", "version": "1", "document_url": "https://example.com/guide.pdf"}
        }
    }
    cases = [
        {"id": case_id, "split": "set", "group": "check", "manual": "test", "query": case_id,
         "expected": [{"code": "K", "page": 5}], "expected_kind": kind}
        for case_id, kind in [("same", "candidates"), ("drift", "candidates"), ("exact", "exact")]
    ]

    class Service:
        def json(self, path, payload=None):
            if payload is None:
                return {"id": "unit", "status": "published", "model": "Unit", "version": "1",
                        "url": "https://example.com/guide.pdf"}, 1
            enabled = payload["rerank"]
            exact = payload["query"] == "exact"
            codes = ["K"] if exact else ["D", "K"]
            if enabled and payload["query"] == "drift":
                codes = ["Z", "K"]
            result = ["K", codes[0]] if enabled and not exact else codes
            matches = [
                {"code": code, "source": {"model": "Unit", "version": "1", "page": 5,
                                          "url": "https://example.com/guide.pdf#page=5"}}
                for code in result[:payload["top_k"]]
            ]
            trace = {"status": ("skipped" if exact else "applied") if enabled else "disabled",
                     "candidate_codes": codes, "model": "unit", "latency_ms": 1.5}
            return {"strategy": "hybrid", "effective_strategy": "exact" if exact else "hybrid",
                    "kind": "exact" if exact else "candidates", "matches": matches, "rerank": trace}, 2

    data = run_rerank_ab(Service(), dataset, cases, 1)
    report = data["rerank_ab"]
    assert report["same_pool_cases"] == 2
    assert report["eligible_case_ids"] == ["same"]
    assert report["pool_mismatch_ids"] == ["drift"]
    assert report["arms"]["rrf"]["eligible"]["recall_at_k"] == 0
    assert report["arms"]["cross_encoder"]["eligible"]["recall_at_k"] == 1
