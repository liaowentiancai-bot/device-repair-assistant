"""Compare Module 3 retrieval strategies against the same pinned manual corpus."""

import argparse
import hashlib
import json
import math
import os
import statistics
import sys
import time
import unicodedata
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


API = "/api/v1"
DATASET = Path(__file__).with_name("dataset.json")
STRATEGIES = ("lexical", "vector", "hybrid")
RETRIEVAL_KINDS = {"exact", "candidates", "insufficient", "clarify"}
SHORTCUTS = {"exact", "guard"}
QA_STATUSES = {"exact", "answered", "insufficient", "clarify", "model_unavailable"}


class EvaluationError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    """Reject redirects for authenticated requests."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, base_url, timeout, *, token=None, username=None, password=None):
        address = urlsplit(base_url)
        if (
            address.scheme not in {"http", "https"}
            or not address.hostname
            or address.username is not None
            or address.password is not None
            or address.path not in ("", "/")
            or address.query
            or address.fragment
        ):
            raise EvaluationError("评测地址须为不含账号凭据、路径、查询或片段的 HTTP(S) 服务地址。")
        if address.scheme == "http" and address.hostname not in {"127.0.0.1", "::1", "localhost"}:
            raise EvaluationError("非本机评测地址须使用 HTTPS。")
        if not token and not (username and password):
            raise EvaluationError("请设置 REPAIR_EVAL_TOKEN，或 REPAIR_EVAL_USERNAME 和 REPAIR_EVAL_PASSWORD。")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.token = token
        self.username = username
        self.password = password
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def login(self):
        data, _ = self._request(
            f"{API}/auth/login", {"username": self.username, "password": self.password}, authenticate=False,
        )
        self.token = data.get("access_token")
        if not isinstance(self.token, str) or not self.token:
            raise EvaluationError("登录响应缺少 access_token。")

    def _request(self, path, payload, *, authenticate=True, digest=False, may_relogin=True):
        if authenticate and self.token is None:
            self.login()
        headers = {"Accept": "application/pdf" if digest else "application/json"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        if authenticate:
            headers["Authorization"] = f"Bearer {self.token}"
        start = time.perf_counter()
        try:
            with self.opener.open(Request(self.base_url + path, data=body, headers=headers), timeout=self.timeout) as resp:
                if digest:
                    if resp.headers.get_content_type() != "application/pdf":
                        raise EvaluationError(f"{path} 未返回 PDF。")
                    data = hashlib.file_digest(resp, "sha256").hexdigest()
                else:
                    data = json.load(resp)
                    if not isinstance(data, dict):
                        raise EvaluationError(f"{path} 未返回 JSON 对象。")
        except HTTPError as error:
            with error:
                if error.code == 401 and authenticate and may_relogin and self.username and self.password:
                    self.login()
                    return self._request(path, payload, digest=digest, may_relogin=False)
                code = error.code
            raise EvaluationError(f"HTTP {code} {path}") from None
        except (OSError, URLError, ValueError) as error:
            raise EvaluationError(f"无法读取 {path}（{type(error).__name__}）。") from None
        return data, round((time.perf_counter() - start) * 1000, 2)

    def json(self, path, payload=None):
        return self._request(path, payload)

    def pdf_digest(self, path):
        return self._request(path, None, digest=True)[0]


def normal(text):
    return " ".join(unicodedata.normalize("NFKC", str(text)).casefold().split())


def alarm_code(text):
    return unicodedata.normalize("NFKC", text).strip().upper()


def manual_path(manual):
    return f"{API}/manuals/{quote(manual['id'], safe='')}"


def same_external_document(actual, expected):
    return (
        (actual.scheme, actual.netloc, normal(actual.path))
        == (expected.scheme, expected.netloc, normal(expected.path))
        and set(parse_qsl(expected.query)) <= set(parse_qsl(actual.query))
    )


def correct_document(url, manual):
    actual = urlsplit(url)
    if manual.get("sha256"):
        return not actual.scheme and not actual.netloc and not actual.query and actual.path == manual_path(manual) + "/pdf"
    return same_external_document(actual, urlsplit(manual["document_url"]))


def verify_manuals(client, manuals, cases):
    verified = {}
    for key in sorted({case["manual"] for case in cases}):
        expected = manuals[key]
        path = manual_path(expected)
        actual, _ = client.json(path)
        if actual.get("id") != expected["id"] or actual.get("status") != "published":
            raise EvaluationError(f"评测手册 {expected['id']} 未发布或 ID 不匹配。")
        for field in ("model", "version"):
            if normal(actual.get(field)) != normal(expected[field]):
                raise EvaluationError(f"评测手册 {expected['id']} 的 {field} 与题集来源不匹配。")
        if not correct_document(actual.get("url", ""), expected):
            raise EvaluationError(f"评测手册 {expected['id']} 的文档位置与题集来源不匹配。")
        if expected.get("sha256") and client.pdf_digest(path + "/pdf") != expected["sha256"]:
            raise EvaluationError(f"评测手册 {expected['id']} 的 PDF SHA-256 与题集来源不匹配。")
        verified[key] = expected
    return verified


def reference(match):
    source = match["source"]
    return {
        "code": alarm_code(match["code"]),
        "model": source["model"],
        "version": source["version"],
        "page": source["page"],
        "url": source["url"],
    }


def scoped_citation(ref, manual):
    return all(normal(ref[field]) == normal(manual[field]) for field in ("model", "version")) and correct_document(
        ref["url"], manual,
    )


def correct_page(ref, expected_page):
    return ref["page"] == expected_page and parse_qsl(urlsplit(ref["url"]).fragment) == [("page", str(expected_page))]


def score(case, manual, matches, top_k):
    expected = {alarm_code(item["code"]): item["page"] for item in case["expected"]}
    references = [reference(item) for item in matches[:top_k]]
    ranks = []
    relevant = set()
    correct_citations = set()
    relevant_citations = 0
    scope_errors = 0
    for rank, ref in enumerate(references, 1):
        scoped = scoped_citation(ref, manual)
        scope_errors += not scoped
        ref["in_scope"] = scoped
        if ref["code"] in expected:
            relevant_citations += 1
            if scoped:
                ranks.append(rank)
                relevant.add(ref["code"])
            ref["correct_citation"] = scoped and correct_page(ref, expected[ref["code"]])
            if ref["correct_citation"]:
                correct_citations.add(ref["code"])
    return {
        "references": references,
        "scope_errors": scope_errors,
        "hit_at_1": ranks[:1] == [1] if expected else None,
        "hit_at_k": bool(ranks) if expected else None,
        "recall_at_k": len(relevant) / len(expected) if expected else None,
        "mrr_at_k": (1 / ranks[0] if ranks else 0) if expected else None,
        "relevant_citations": relevant_citations,
        "correct_citations": sum(ref.get("correct_citation", False) for ref in references),
        "expected_citations_covered": correct_citations == expected.keys(),
    }


def execution_mode(requested, effective, fallback_reason):
    if effective in SHORTCUTS and not fallback_reason:
        return "shortcut"
    if effective not in STRATEGIES:
        raise EvaluationError("检索响应提供了未知的 effective_strategy。")
    if effective == requested and not fallback_reason:
        return "backend"
    return "fallback"


def strategy_result(requested, result):
    if result["strategy"] != requested:
        raise EvaluationError("检索响应的 strategy 与请求不一致。")
    effective = result["effective_strategy"]
    fallback_reason = result.get("fallback_reason")
    if fallback_reason is not None and not isinstance(fallback_reason, str):
        raise EvaluationError("检索响应的 fallback_reason 须为字符串或 null。")
    execution = execution_mode(requested, effective, fallback_reason)
    return {
        "effective_strategy": effective, "execution": execution,
        "fallback_reason": (fallback_reason or "unspecified") if execution == "fallback" else None,
    }


def retrieval_case(client, case, manual, strategy, top_k, *, rerank=None):
    outcome = {
        "id": case["id"], "split": case["split"], "group": case["group"],
        "manual_id": manual["id"], "query": case["query"], "expected": case["expected"],
        "expected_kind": case["expected_kind"], "requested_strategy": strategy,
    }
    try:
        payload = {
            "manual_id": manual["id"], "query": case["query"], "strategy": strategy, "top_k": top_k,
        }
        if rerank is not None:
            payload["rerank"] = rerank
            outcome["arm"] = "cross_encoder" if rerank else "rrf"
        result, elapsed = client.json(f"{API}/retrieve", payload)
        if result["kind"] not in RETRIEVAL_KINDS:
            raise EvaluationError("检索响应提供了未知的 kind。")
        matches = result["matches"]
        if not isinstance(matches, list) or len(matches) > top_k:
            raise EvaluationError("检索响应的 matches 类型或数量超出契约。")
        if rerank is not None:
            trace = result["rerank"]
            status = trace["status"]
            codes = trace["candidate_codes"]
            if status not in {"disabled", "applied", "skipped", "fallback"} or (status == "disabled") != (not rerank):
                raise EvaluationError("重排状态与请求不符。")
            if (
                not isinstance(codes, list) or any(not isinstance(code, str) for code in codes)
                or len(codes) != len(set(codes)) or len(codes) > 10
            ):
                raise EvaluationError("重排候选池数据无效。")
            actual = [match["code"] for match in matches]
            if (
                len(actual) != min(top_k, len(codes)) or len(actual) != len(set(actual))
                or not set(actual) <= set(codes) or (status != "applied" and actual != codes[:len(actual)])
            ):
                raise EvaluationError("检索输出与候选池不一致。")
            outcome["rerank"] = trace
        outcome.update(strategy_result(strategy, result))
        outcome.update(score(case, manual, matches, top_k))
        kind_correct = result["kind"] == case["expected_kind"]
        outcome.update(
            latency_ms=elapsed, kind=result["kind"], kind_correct=kind_correct,
            no_answer_correct=(kind_correct and not matches) if not case["expected"] else None,
        )
        outcome["strict_pass"] = (
            kind_correct and outcome["scope_errors"] == 0
            and (outcome["expected_citations_covered"] if case["expected"] else not matches)
        )
    except (EvaluationError, KeyError, TypeError, ValueError, AttributeError) as error:
        outcome.update(score(case, manual, [], top_k))
        outcome.update(
            error=str(error), execution="error", kind_correct=False, strict_pass=False,
            no_answer_correct=False if not case["expected"] else None,
        )
    return outcome


def mean(values):
    return round(statistics.fmean(values), 4) if values else None


def latency(rows):
    values = sorted(row["latency_ms"] for row in rows if "latency_ms" in row)
    if not values:
        return None
    return {
        "count": len(values), "p50_ms": round(statistics.median(values), 2),
        "p95_ms": values[math.ceil(len(values) * 0.95) - 1],
    }


def summary(rows):
    positives = [row for row in rows if row["expected"]]
    negatives = [row for row in rows if not row["expected"]]
    relevant = sum(row["relevant_citations"] for row in rows)
    cited = sum(row["correct_citations"] for row in rows)
    return {
        "cases": len(rows), "positive_cases": len(positives), "negative_cases": len(negatives),
        "hit_at_1": mean([row["hit_at_1"] for row in positives]),
        "hit_at_k": mean([row["hit_at_k"] for row in positives]),
        "recall_at_k": mean([row["recall_at_k"] for row in positives]),
        "mrr_at_k": mean([row["mrr_at_k"] for row in positives]),
        "no_answer_accuracy": mean([row["no_answer_correct"] for row in negatives]),
        "kind_accuracy": mean([row["kind_correct"] for row in rows]),
        "strict_passes": sum(row["strict_pass"] for row in rows),
        "scope_errors": sum(row["scope_errors"] for row in rows),
        "relevant_citations": relevant, "correct_citations": cited,
        "citation_accuracy": round(cited / relevant, 4) if relevant else None,
        "kind_counts": dict(Counter(row.get("kind", "request_error") for row in rows)),
        "effective_strategy_counts": dict(Counter(row.get("effective_strategy", "request_error") for row in rows)),
        "execution_counts": dict(Counter(row["execution"] for row in rows)),
        "fallback_reasons": dict(Counter(row["fallback_reason"] for row in rows if row.get("fallback_reason"))),
        "latency": latency(rows),
    }


def compare(rows):
    by_strategy = {
        strategy: [row for row in rows if row["requested_strategy"] == strategy]
        for strategy in STRATEGIES
    }
    backend_cases = {
        strategy: {row["id"] for row in outcomes if row["execution"] == "backend"}
        for strategy, outcomes in by_strategy.items()
    }
    shared = set.intersection(*backend_cases.values())
    return {
        "paired_backend_case_ids": sorted(shared),
        "strategies": {
            strategy: {
                "observed": summary(outcomes),
                "effective_only": summary([row for row in outcomes if row["id"] in backend_cases[strategy]]),
                "paired_backends": summary([row for row in outcomes if row["id"] in shared]),
            }
            for strategy, outcomes in by_strategy.items()
        },
    }


def retrieve(client, manuals, cases, top_k):
    outcomes = []
    for index, case in enumerate(cases):
        offset = index % len(STRATEGIES)
        current_order = STRATEGIES[offset:] + STRATEGIES[:offset]
        for strategy in current_order:
            outcomes.append(retrieval_case(client, case, manuals[case["manual"]], strategy, top_k))
    return outcomes


def warm_embeddings(client, manuals, cases, top_k):
    outcomes = []
    for key, manual in manuals.items():
        case = next(
            (row for row in cases if row["manual"] == key and row["expected_kind"] == "candidates"), None,
        )
        if case is None:
            outcomes.append({"manual_id": manual["id"], "execution": "skipped", "reason": "no_candidate_query"})
            continue
        result = retrieval_case(client, case, manual, "vector", top_k)
        fields = ("id", "manual_id", "query", "kind", "effective_strategy", "execution", "fallback_reason",
                  "latency_ms", "error")
        outcomes.append({field: result[field] for field in fields if field in result})
    return outcomes


def warm_rerank(client, manuals, cases, top_k):
    outcomes = []
    for key, manual in manuals.items():
        sample = next((case for case in cases if case["manual"] == key and case["expected_kind"] == "candidates"), None)
        if sample is not None:
            row = retrieval_case(client, sample, manual, "hybrid", top_k, rerank=True)
            fields = ("id", "manual_id", "arm", "execution", "fallback_reason", "rerank", "latency_ms", "error")
            outcomes.append({field: row[field] for field in fields if field in row})
    return outcomes


def compare_rerank(rows):
    baseline = {row["id"]: row for row in rows if row["arm"] == "rrf"}
    reranked = {row["id"]: row for row in rows if row["arm"] == "cross_encoder"}
    observed_ids = {case_id for case_id in baseline if "rerank" in baseline[case_id] and "rerank" in reranked[case_id]}
    mismatches = sorted(case_id for case_id in observed_ids if (
        baseline[case_id]["rerank"]["candidate_codes"] != reranked[case_id]["rerank"]["candidate_codes"]
    ))
    eligible = sorted(case_id for case_id in observed_ids if (
        baseline[case_id]["execution"] == "backend" and reranked[case_id]["execution"] == "backend"
        and reranked[case_id]["rerank"]["status"] == "applied" and case_id not in mismatches
    ))
    reordered = [
        case_id for case_id in eligible
        if baseline[case_id]["references"] != reranked[case_id]["references"]
    ]
    return {
        "same_pool_cases": len(observed_ids) - len(mismatches),
        "pool_mismatch_ids": mismatches,
        "eligible_case_ids": eligible,
        "changed_top_k_ids": reordered,
        "cross_encoder_statuses": dict(Counter(row.get("rerank", {}).get("status", "request_error") for row in reranked.values())),
        "cross_encoder_reasons": dict(Counter(
            row["rerank"]["reason"] for row in reranked.values() if row.get("rerank", {}).get("reason")
        )),
        "cross_encoder_model": next((row["rerank"]["model"] for row in reranked.values() if row.get("rerank", {}).get("model")), None),
        "cross_encoder_stage_latency": latency([
            {"latency_ms": reranked[case_id]["rerank"]["latency_ms"]}
            for case_id in eligible
            if isinstance(reranked[case_id]["rerank"].get("latency_ms"), (int, float))
        ]),
        "arms": {
            name: {"all": summary(list(arm.values())), "eligible": summary([arm[case_id] for case_id in eligible])}
            for name, arm in (("rrf", baseline), ("cross_encoder", reranked))
        },
    }


def run_rerank_ab(client, dataset, cases, top_k, *, warmup=False):
    manuals = verify_manuals(client, dataset["manuals"], cases)
    heated = warm_rerank(client, manuals, cases, top_k) if warmup else None
    outcomes = []
    for index, case in enumerate(cases):
        for rerank in ((False, True) if index % 2 == 0 else (True, False)):
            outcomes.append(retrieval_case(client, case, manuals[case["manual"]], "hybrid", top_k, rerank=rerank))
    return {
        "verified_manuals": manuals, "warmup": heated,
        "rerank_ab": compare_rerank(outcomes),
        "splits": {
            split: compare_rerank([row for row in outcomes if row["split"] == split])
            for split in dict.fromkeys(case["split"] for case in cases)
        },
        "retrieval_outcomes": outcomes, "qa": None,
        "comparison_note": (
            "A 保留 RRF 顺序，B 在同一池重排。两个请求的顺序交替。全量保留快捷路径与降级。"
            "eligible 仅含实际运行 Cross-Encoder 且池顺序完全相同的配对样本。预热请求独立记录。"
        ),
    }


def quotes_from_sources(quotes, sources):
    if not isinstance(quotes, list) or not quotes or len(quotes) != len(sources):
        return False
    for quote_text, match in zip(quotes, sources, strict=True):
        if not isinstance(quote_text, str) or not quote_text.strip():
            return False
        texts = (match.get("summary"), match.get("excerpt"), match["source"].get("excerpt"))
        for line in quote_text.splitlines():
            if line.strip() and not any(line in text for text in texts if isinstance(text, str)):
                return False
    return True


def agent_answer(client, manual_id, question, strategy):
    result, elapsed = client.json(f"{API}/agent/runs", {
        "manual_id": manual_id, "query": question, "intent": "answer", "strategy": strategy, "max_steps": 2,
    })
    trace = result["trace"]
    retrieval = result["retrieval"]
    strategy_details = strategy_result(strategy, retrieval)
    if (
        trace["manual_id"] != manual_id or trace["intent"] != "answer" or trace["requested_strategy"] != strategy
        or trace["effective_strategy"] != strategy_details["effective_strategy"]
    ):
        raise EvaluationError("Agent 轨迹的手册、意图或策略与请求及检索结果不一致。")
    matches = retrieval["matches"]
    if retrieval["kind"] not in RETRIEVAL_KINDS or not isinstance(matches, list):
        raise EvaluationError("Agent 轨迹提供了未知检索状态或无效证据。")
    status = trace["status"]
    answer = result["answer"]
    if answer is None:
        if status not in {"clarify", "insufficient"} or retrieval["kind"] != status or matches:
            raise EvaluationError("Agent 结束状态与缺少答案的结果不一致。")
        answer = {"status": status, "answer": retrieval["reason"], "sources": [], "quotes": []}
    else:
        answer_status = answer["status"]
        expected_status = "completed" if answer_status in {"exact", "answered"} else answer_status
        if status != expected_status:
            raise EvaluationError("Agent 轨迹状态与问答状态不一致。")
    evidence = [reference(match) for match in matches]
    metadata = {
        **strategy_details, "trace_status": status, "run_id": trace["run_id"],
        "sources_within_retrieval": all(reference(source) in evidence for source in answer["sources"]),
    }
    return answer, elapsed, metadata


def questions(client, manuals, cases, top_k, *, strategy=None):
    route = f"{API}/agent/runs" if strategy else f"{API}/ask"
    outcomes = []
    for case in cases:
        if "qa" not in case:
            continue
        manual = manuals[case["manual"]]
        expected = case["qa"]
        row = {"id": case["id"], "split": case["split"], "manual_id": manual["id"], **expected}
        try:
            if strategy:
                result, elapsed, metadata = agent_answer(client, manual["id"], expected["question"], strategy)
                row.update(metadata)
            else:
                result, elapsed = client.json(route, {
                    "manual_id": manual["id"], "question": expected["question"],
                })
            status = result["status"]
            sources = result["sources"]
            if status not in QA_STATUSES or not isinstance(sources, list):
                raise EvaluationError("问答响应提供了未知状态或无效来源。")
            row.update(score(case, manual, sources, max(top_k, len(sources))))
            quotes = result.get("quotes") or []
            verified = quotes_from_sources(quotes, sources) if status == "answered" else None
            acceptable_sources = (
                row["expected_citations_covered"] and row["correct_citations"] == len(sources)
                if case["expected"] else not sources
            )
            row.update(
                latency_ms=elapsed, status=status, answer=result["answer"], model=result.get("model"),
                quote_count=len(quotes), quotes_verified=verified,
                strict_pass=status == expected["expected_status"] and acceptable_sources
                and (status != "answered" or verified) and row.get("sources_within_retrieval", True),
            )
        except (EvaluationError, KeyError, TypeError, ValueError, AttributeError) as error:
            row.update(status="request_error", error=str(error), strict_pass=False)
        outcomes.append(row)
    return {
        "route": route, "requested_strategy": strategy,
        "cases": len(outcomes), "status_counts": dict(Counter(row["status"] for row in outcomes)),
        "execution_counts": dict(Counter(row["execution"] for row in outcomes if "execution" in row)),
        "strict_passes": sum(row["strict_pass"] for row in outcomes),
        "latency": latency(outcomes), "outcomes": outcomes,
        "note": "逐字引用和来源页可自动核对。生成文本是否保留适用范围和不确定性，以每题 review 提示人工复核。",
    }


def run(client, dataset, cases, top_k, *, ask=False, ask_strategy=None, warmup=False):
    manuals = verify_manuals(client, dataset["manuals"], cases)
    warmup_outcomes = warm_embeddings(client, manuals, cases, top_k) if warmup else None
    outcomes = retrieve(client, manuals, cases, top_k)
    return {
        "verified_manuals": manuals,
        "warmup": warmup_outcomes,
        "overall": compare(outcomes),
        "splits": {
            split: compare([row for row in outcomes if row["split"] == split])
            for split in dict.fromkeys(case["split"] for case in cases)
        },
        "groups": {
            group: compare([row for row in outcomes if row["group"] == group])
            for group in dict.fromkeys(case["group"] for case in cases)
        },
        "retrieval_outcomes": outcomes,
        "qa": questions(client, manuals, cases, top_k, strategy=ask_strategy) if ask else None,
    }


def cli(argv=None):
    parser = argparse.ArgumentParser(description="在相同的手册和题集上比较词法、向量和混合检索。")
    parser.add_argument("--base-url", default=os.getenv("REPAIR_EVAL_URL", "http://127.0.0.1:8010"))
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--split", action="append", help="仅运行所选题集分组。可重复使用。")
    parser.add_argument("--top-k", type=int, choices=range(1, 11), default=3)
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--ask", action="store_true", help="额外检查已标注的问答响应、引用和状态。")
    parser.add_argument("--ask-strategy", choices=STRATEGIES, help="通过 Agent 按指定策略评测问答，需同时指定 --ask。")
    parser.add_argument("--rerank-ab", action="store_true", help="固定混合检索候选池，比较 RRF 与 Cross-Encoder 重排。")
    parser.add_argument("--warmup", action="store_true", help="计时前对每份有描述题的手册发出一次向量检索请求。")
    parser.add_argument("--require-effective", action="store_true", help="有检索策略降级或没有可比较的实际策略样本时返回失败。")
    parser.add_argument("--min-paired-hybrid-recall", type=float, help="共同实际运行样本的混合检索 Recall@k 下限（0–1）。")
    args = parser.parse_args(argv)
    if args.ask_strategy and not args.ask:
        parser.error("--ask-strategy 需同时指定 --ask。")
    if args.rerank_ab and args.ask:
        parser.error("--rerank-ab 比较检索阶段。请单独运行 --ask。")
    if args.timeout <= 0 or not math.isfinite(args.timeout):
        parser.error("--timeout 必须为有限正数。")
    if args.min_paired_hybrid_recall is not None and not 0 <= args.min_paired_hybrid_recall <= 1:
        parser.error("--min-paired-hybrid-recall 须在 0–1 之间。")
    return args


def main(argv=None):
    args = cli(argv)
    try:
        raw = args.dataset.read_bytes()
        dataset = json.loads(raw)
        if dataset["schema_version"] != 1:
            raise EvaluationError("不支持该题集 schema_version。")
        ids = [case["id"] for case in dataset["cases"]]
        if len(ids) != len(set(ids)):
            raise EvaluationError("题集含重复题号。")
        available = {case["split"] for case in dataset["cases"]}
        splits = set(args.split or available)
        if splits - available:
            raise EvaluationError(f"未知题集分组：{', '.join(sorted(splits - available))}。")
        cases = [case for case in dataset["cases"] if case["split"] in splits]
        if not cases:
            raise EvaluationError("本次评测没有题目。")
        client = Client(
            args.base_url, args.timeout, token=os.getenv("REPAIR_EVAL_TOKEN"),
            username=os.getenv("REPAIR_EVAL_USERNAME"), password=os.getenv("REPAIR_EVAL_PASSWORD"),
        )
        report = {
            "schema_version": 1,
            "dataset_id": dataset["id"], "dataset_sha256": hashlib.sha256(raw).hexdigest(),
            "provenance": dataset["provenance"], "selected_splits": sorted(splits),
            "base_url": client.base_url, "top_k": args.top_k, "started_at": datetime.now(UTC).isoformat(),
            "comparison_note": (
                "observed 含快捷路径与降级。effective_only 仅含所选策略实际执行。"
                "paired_backends 只比较三种策略都实际执行的同一批样本。延迟为单进程 HTTP 请求耗时，"
                "按题轮换策略顺序，缓存状态仍可能不同。"
            ),
        }
        if args.rerank_ab:
            report.update(run_rerank_ab(client, dataset, cases, args.top_k, warmup=args.warmup))
        else:
            report.update(run(
                client, dataset, cases, args.top_k, ask=args.ask, ask_strategy=args.ask_strategy, warmup=args.warmup,
            ))
        failures = []
        if any(row["execution"] == "error" for row in report["retrieval_outcomes"]):
            failures.append("检索请求或响应契约错误")
        if any(row["scope_errors"] for row in report["retrieval_outcomes"]):
            failures.append("检索引用超出选定手册范围")
        if args.ask and report["qa"]["status_counts"].get("request_error"):
            failures.append("问答请求或响应契约错误")
        qa_fallback = args.ask and report["qa"]["execution_counts"].get("fallback")
        if args.rerank_ab:
            comparison = report["rerank_ab"]
            if comparison["pool_mismatch_ids"]:
                failures.append("A/B 候选池不一致")
            missing_backend = not comparison["eligible_case_ids"] or comparison["cross_encoder_statuses"].get("fallback")
            paired_recall = comparison["arms"]["cross_encoder"]["eligible"]["recall_at_k"]
        else:
            missing_backend = not report["overall"]["paired_backend_case_ids"]
            paired_recall = report["overall"]["strategies"]["hybrid"]["paired_backends"]["recall_at_k"]
        if args.require_effective and (
            any(row["execution"] == "fallback" for row in report["retrieval_outcomes"])
            or missing_backend or qa_fallback
        ):
            failures.append("检索后端降级或缺少共同实际运行样本")
        if args.min_paired_hybrid_recall is not None and (
            paired_recall is None or paired_recall < args.min_paired_hybrid_recall
        ):
            failures.append("共同实际运行样本上的混合检索召回低于阈值或未测得")
        report["gate_failures"] = failures
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    except (EvaluationError, KeyError, TypeError, ValueError, OSError) as error:
        print(f"评测无法完成：{error}", file=sys.stderr)
        return 2

    print(f"{dataset['id']} 共 {len(cases)} 题，报告已写入 {args.report}。")
    if args.rerank_ab:
        comparison = report["rerank_ab"]
        for arm, sections in comparison["arms"].items():
            all_cases, eligible = sections["all"], sections["eligible"]
            print(
                f"{arm} · 全量 Recall@{args.top_k} {all_cases['recall_at_k']} · MRR {all_cases['mrr_at_k']}"
                f" · P95 {(all_cases['latency'] or {}).get('p95_ms')} ms"
                f" · 实际重排配对 {eligible['cases']} 题，Recall {eligible['recall_at_k']}，MRR {eligible['mrr_at_k']}"
            )
        print(f"重排状态 {comparison['cross_encoder_statuses']}")
        for failure in failures:
            print(failure, file=sys.stderr)
        return int(bool(failures))
    for strategy, sections in report["overall"]["strategies"].items():
        observed = sections["observed"]
        paired = sections["paired_backends"]
        print(
            f"{strategy} · Hit@{args.top_k} {observed['hit_at_k']} · Recall@{args.top_k} "
            f"{observed['recall_at_k']} · 共同实际运行 Recall {paired['recall_at_k']} "
            f"· 降级 {observed['execution_counts'].get('fallback', 0)}"
        )
    for failure in failures:
        print(failure, file=sys.stderr)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
