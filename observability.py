import json
import logging
from os import getpid
from time import perf_counter

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest


logger = logging.getLogger("uvicorn.error.repair")


class Observability:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        Gauge("repair_worker_pid", "Process ID of the worker serving this scrape.", registry=self.registry).set(getpid())
        self.http_count = Counter(
            "repair_http_requests", "Application HTTP responses.",
            ("method", "route", "status"), registry=self.registry,
        )
        self.http_seconds = Histogram(
            "repair_http_request_seconds", "Time to produce the HTTP response headers.",
            ("method", "route"), registry=self.registry,
        )
        self.retrieval_count = Counter(
            "repair_retrieval_requests", "Retrieval decisions.",
            ("requested", "effective", "kind"), registry=self.registry,
        )
        self.retrieval_seconds = Histogram(
            "repair_retrieval_seconds", "Online retrieval duration.",
            ("requested", "effective"), registry=self.registry,
        )
        self.agent_count = Counter(
            "repair_agent_runs", "Persisted agent runs.",
            ("intent", "status"), registry=self.registry,
        )
        self.agent_step_seconds = Histogram(
            "repair_agent_step_seconds", "Duration of individual controlled tools.",
            ("tool",), registry=self.registry,
        )
        self.db_connections = Gauge(
            "repair_db_pool_connections", "Physical connections in this process's pool.",
            ("state",), registry=self.registry,
        )
        self.db_waiters = Gauge(
            "repair_db_pool_waiting_requests", "Requests queued for this process's connection pool.",
            registry=self.registry,
        )

    def http(self, request, status: int, request_id: str, started: float) -> None:
        method = request.method if request.method in {"GET", "POST", "PATCH", "HEAD", "OPTIONS"} else "other"
        route = getattr(request.scope.get("route"), "path", None)
        if route is None:
            route = "/static" if request.url.path.startswith("/static/") else "unmatched"
        seconds = perf_counter() - started
        self.http_count.labels(method, route, str(status)).inc()
        self.http_seconds.labels(method, route).observe(seconds)
        logger.info(json.dumps({
            "event": "http_request", "request_id": request_id, "method": method,
            "route": route, "status": status, "elapsed_ms": round(seconds * 1000, 2), "worker_pid": getpid(),
        }, separators=(",", ":")))

    def retrieval(self, requested: str, effective: str, kind: str, started: float) -> None:
        self.retrieval_count.labels(requested, effective, kind).inc()
        self.retrieval_seconds.labels(requested, effective).observe(perf_counter() - started)

    def agent(self, intent: str, status: str, steps: list, request_id: str, run_id: str) -> None:
        self.agent_count.labels(intent, status).inc()
        for step in steps:
            self.agent_step_seconds.labels(step.tool).observe(step.elapsed_ms / 1000)
        logger.info(json.dumps({
            "event": "agent_run", "request_id": request_id, "run_id": run_id,
            "intent": intent, "status": status, "tools": [step.tool for step in steps], "worker_pid": getpid(),
        }, separators=(",", ":")))

    def metrics(self, pool_stats: dict[str, int]) -> bytes:
        if pool_stats:
            self.db_connections.labels("allocated").set(pool_stats["pool_size"])
            self.db_connections.labels("available").set(pool_stats["pool_available"])
            self.db_waiters.set(pool_stats["requests_waiting"])
        return generate_latest(self.registry)
