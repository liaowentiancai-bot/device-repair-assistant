import json

import pytest

from eval import run as evaluator


MANUAL = {
    "id": "atv320-full-v06",
    "model": "ATV320",
    "version": "NVE41295 · 06",
    "document_url": "https://example.com/ATV320.pdf",
    "sha256": "a" * 64,
}
CASES = [
    {
        "id": "A", "split": "holdout", "group": "paraphrase", "manual": "atv320",
        "query": "feedback missing", "expected_kind": "candidates",
        "expected": [{"code": "SPF", "page": 418}],
        "qa": {"question": "feedback missing?", "expected_status": "answered", "review": "check quote"},
    },
    {
        "id": "B", "split": "holdout", "group": "paraphrase", "manual": "atv320",
        "query": "power dropped", "expected_kind": "candidates",
        "expected": [{"code": "USF", "page": 420}],
    },
    {
        "id": "C", "split": "benchmark", "group": "exact", "manual": "atv320",
        "query": "OBF", "expected_kind": "exact",
        "expected": [{"code": "OBF", "page": 412}],
    },
    {
        "id": "D", "split": "holdout", "group": "model_conflict", "manual": "atv320",
        "query": "ATV12 OBF", "expected_kind": "clarify", "expected": [],
    },
]
DATASET = {
    "schema_version": 1, "id": "unit-case-data", "provenance": {"unit": "fixtures"},
    "manuals": {"atv320": MANUAL}, "cases": CASES,
}


def match(code, page, *, model=None, anchor=None):
    return {
        "code": code, "summary": "Feedback signal missing.",
        "source": {
            "model": model or MANUAL["model"], "version": MANUAL["version"], "page": page,
            "url": f"/api/v1/manuals/{MANUAL['id']}/pdf#page={page if anchor is None else anchor}",
        },
    }


class FakeService:
    def __init__(self, *, vector_fallback=True, corrupt_quote=False):
        self.requests = []
        self.vector_fallback = vector_fallback
        self.corrupt_quote = corrupt_quote

    def json(self, path, payload=None):
        self.requests.append((path, payload))
        if path.startswith("/api/v1/manuals/"):
            return {
                **MANUAL, "status": "published", "url": path + "/pdf",
            }, 1
        if path.endswith("/ask"):
            quote = "Invented conclusion" if self.corrupt_quote else "Feedback signal missing."
            return {
                "status": "answered", "answer": "SPF", "model": "fake",
                "sources": [match("SPF", 418)], "quotes": [quote],
            }, 7
        strategy = payload["strategy"]
        case = next(case for case in CASES if case["query"] == payload["query"])
        kind = case["expected_kind"]
        effective = strategy
        fallback = None
        if kind == "exact":
            effective = "exact"
        if kind == "clarify":
            effective = "guard"
        if case["id"] == "B" and strategy == "vector" and self.vector_fallback:
            effective = "lexical"
            fallback = "embedding_unavailable"
        matches = [match(**item) for item in case["expected"]]
        if case["id"] == "A" and strategy == "lexical":
            matches = [match("ANF", 404), match("SPF", 418, anchor=417)]
        return {
            "strategy": strategy, "effective_strategy": effective, "fallback_reason": fallback,
            "kind": kind, "matches": matches,
        }, 3

    def pdf_digest(self, path):
        self.requests.append((path, None))
        return MANUAL["sha256"]


def test_compare_excludes_shortcuts_and_backend_fallbacks_from_paired_slice():
    client = FakeService()
    report = evaluator.run(client, DATASET, CASES, 3, ask=True)
    overall = report["overall"]
    vector = overall["strategies"]["vector"]
    assert overall["paired_backend_case_ids"] == ["A"]
    assert vector["observed"]["execution_counts"] == {"backend": 1, "fallback": 1, "shortcut": 2}
    assert vector["observed"]["fallback_reasons"] == {"embedding_unavailable": 1}
    assert vector["observed"]["hit_at_k"] == 1
    assert vector["effective_only"]["cases"] == 1
    assert vector["observed"]["no_answer_accuracy"] == 1
    assert vector["observed"]["kind_counts"]["clarify"] == 1
    lexical = overall["strategies"]["lexical"]["paired_backends"]
    assert lexical["hit_at_1"] == 0
    assert lexical["hit_at_k"] == 1
    assert lexical["mrr_at_k"] == 0.5
    assert lexical["citation_accuracy"] == 0
    assert report["qa"]["strict_passes"] == 1
    assert report["qa"]["outcomes"][0]["quotes_verified"] is True

    requests = [payload for path, payload in client.requests if path.endswith("/retrieve")]
    assert len(requests) == len(CASES) * len(evaluator.STRATEGIES)
    assert {payload["top_k"] for payload in requests} == {3}
    assert {payload["manual_id"] for payload in requests} == {MANUAL["id"]}
    assert report["splits"]["holdout"]["strategies"]["lexical"]["observed"]["cases"] == 3


def test_wrong_manual_with_same_alarm_code_fails_citation_scope():
    row = evaluator.score(CASES[2], MANUAL, [match("OBF", 412, model="ATV12")], 3)
    assert row["hit_at_1"] is False
    assert row["scope_errors"] == 1
    assert row["expected_citations_covered"] is False


def test_negative_case_request_error_cannot_score_as_correct_abstention():
    class BrokenService:
        def json(self, path, payload):
            raise evaluator.EvaluationError("HTTP 503")

    row = evaluator.retrieval_case(BrokenService(), CASES[-1], MANUAL, "hybrid", 1)
    assert row["execution"] == "error"
    assert not row["no_answer_correct"]
    assert evaluator.summary([row])["no_answer_accuracy"] == 0


def test_rejects_unverified_pdf_and_unmatched_qa_quote():
    class BadPdf(FakeService):
        def pdf_digest(self, path):
            return "b" * 64

    with pytest.raises(evaluator.EvaluationError, match="SHA-256"):
        evaluator.run(BadPdf(), DATASET, CASES, 3)

    report = evaluator.run(FakeService(corrupt_quote=True), DATASET, CASES, 3, ask=True)
    assert report["qa"]["strict_passes"] == 0
    assert report["qa"]["outcomes"][0]["quotes_verified"] is False


def test_ci_gate_writes_report_before_exiting_on_fallback_and_keeps_auth_private(monkeypatch, tmp_path):
    dataset_path = tmp_path / "fixture.json"
    dataset_path.write_text(json.dumps(DATASET), encoding="utf-8")
    output = tmp_path / "report.json"
    monkeypatch.setenv("REPAIR_EVAL_TOKEN", "fake-token-kept-out-of-report")
    fake = FakeService()
    fake.base_url = "http://127.0.0.1:8010"
    monkeypatch.setattr(evaluator, "Client", lambda *args, **kwargs: fake)

    status = evaluator.main(["--dataset", str(dataset_path), "--report", str(output), "--require-effective"])

    assert status == 1
    raw_report = output.read_text(encoding="utf-8")
    assert "fake-token-kept-out-of-report" not in raw_report
    assert json.loads(raw_report)["gate_failures"]


def test_warmup_and_controlled_qa_preserve_timing_and_evidence_boundaries():
    negative = {
        **CASES[-1],
        "qa": {"question": "ATV12 OBF", "expected_status": "clarify", "review": "model choice"},
    }
    cases = [*CASES[:-1], negative]

    class FakeAgent(FakeService):
        def json(self, path, payload=None):
            if not path.endswith("/agent/runs"):
                return super().json(path, payload)
            self.requests.append((path, payload))
            mismatch = payload["query"] == "ATV12 OBF"
            effective = "guard" if mismatch else "lexical"
            matches = [] if mismatch else [match("SPF", 418)]
            answer = None if mismatch else {
                "status": "answered", "answer": "SPF", "sources": matches, "quotes": ["Feedback signal missing."],
            }
            return {
                "trace": {
                    "run_id": "test-run", "manual_id": MANUAL["id"], "intent": "answer",
                    "requested_strategy": "hybrid", "effective_strategy": effective,
                    "status": "clarify" if mismatch else "completed",
                },
                "retrieval": {
                    "kind": "clarify" if mismatch else "candidates", "matches": matches,
                    "strategy": "hybrid", "effective_strategy": effective,
                    "fallback_reason": None if mismatch else "embedding_unavailable",
                    "reason": "correct the model" if mismatch else "",
                },
                "answer": answer,
            }, 7

    client = FakeAgent()
    report = evaluator.run(client, DATASET, cases, 3, ask=True, ask_strategy="hybrid", warmup=True)
    assert len(report["retrieval_outcomes"]) == len(cases) * len(evaluator.STRATEGIES)
    assert report["warmup"][0]["id"] == "A"
    assert report["warmup"][0]["effective_strategy"] == "vector"
    assert client.requests[2][1]["strategy"] == "vector"
    assert report["qa"]["route"] == "/api/v1/agent/runs"
    assert report["qa"]["requested_strategy"] == "hybrid"
    assert report["qa"]["execution_counts"] == {"fallback": 1, "shortcut": 1}
    assert report["qa"]["strict_passes"] == 2
    supported, clarified = report["qa"]["outcomes"]
    assert supported["sources_within_retrieval"] and supported["quotes_verified"]
    assert supported["fallback_reason"] == "embedding_unavailable"
    assert clarified["status"] == "clarify" and clarified["answer"] == "correct the model"

    payloads = [payload for path, payload in client.requests if path.endswith("/agent/runs")]
    assert {payload["intent"] for payload in payloads} == {"answer"}
    assert {payload["max_steps"] for payload in payloads} == {2}


def test_ask_strategy_requires_ask(tmp_path):
    with pytest.raises(SystemExit) as error:
        evaluator.cli(["--ask-strategy", "hybrid", "--report", str(tmp_path / "report.json")])
    assert error.value.code == 2
