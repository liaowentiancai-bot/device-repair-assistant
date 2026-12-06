"""Compare direct and pooled connections over real loopback HTTP."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import socket
from threading import Event, Thread
from time import monotonic, perf_counter, sleep
from uuid import uuid4

import httpx
from sqlalchemy.engine import make_url
import uvicorn

from app import create_app
from database import PoolSettings, connect


@contextmanager
def serve(application):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(application, log_level="warning", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.02)
            if not server.started:
                raise RuntimeError("Benchmark server failed to start.")
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(12)
            if thread.is_alive():
                raise RuntimeError("Benchmark server did not stop.")


def percentile(values: list[float], proportion: float) -> float:
    return round(values[max(0, math.ceil(len(values) * proportion) - 1)], 2)


def measure(
    database_url: str, observer_url: str, credentials: dict, mode: str, args: argparse.Namespace,
) -> dict:
    name = "repair-pool-bench-" + mode + "-" + uuid4().hex[:8]
    tagged_url = make_url(database_url).update_query_dict(
        {"application_name": name},
    ).render_as_string(hide_password=False)
    app = create_app(
        tagged_url, uuid4().hex + uuid4().hex,
        pool_settings=PoolSettings(mode=mode, max_size=args.pool_size),
    )
    samples = []
    sampler_errors = []
    stop = Event()

    def sample():
        try:
            with connect(observer_url) as connection:
                connection.autocommit = True
                while not stop.is_set():
                    row = connection.execute(
                        "SELECT count(*) AS sessions FROM pg_stat_activity WHERE application_name = %s", (name,),
                    ).fetchone()
                    samples.append(row["sessions"])
                    stop.wait(args.sample_ms / 1000)
        except Exception as exc:
            sampler_errors.append(type(exc).__name__)

    with serve(app) as endpoint, httpx.Client(
        base_url=endpoint, trust_env=False, timeout=10,
        limits=httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency),
    ) as client:
        login = client.post("/api/v1/auth/login", json=credentials)
        login.raise_for_status()
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}

        def request(_):
            started = perf_counter()
            try:
                response = client.get("/api/v1/devices?page=1&page_size=20", headers=headers)
                elapsed_ms = (perf_counter() - started) * 1000
                return elapsed_ms, response.status_code
            except httpx.RequestError:
                return (perf_counter() - started) * 1000, 0

        monitor = Thread(target=sample, daemon=True)
        with ThreadPoolExecutor(max_workers=args.concurrency) as threads:
            warmup = list(threads.map(request, range(args.concurrency)))
            if any(status != 200 for _, status in warmup):
                raise RuntimeError("Warmup did not reach the device list successfully.")
            monitor.start()
            try:
                started = perf_counter()
                results = list(threads.map(request, range(args.requests)))
                duration = perf_counter() - started
            finally:
                stop.set()
                monitor.join(8)
        if sampler_errors or not samples or monitor.is_alive():
            raise RuntimeError("PostgreSQL session sampling failed. Check the observer database URL.")

    timings = sorted(elapsed for elapsed, _ in results)
    failures = [status for _, status in results if status != 200]
    return {
        "mode": mode, "concurrency": args.concurrency, "requests": args.requests,
        "p50_ms": percentile(timings, 0.50), "p95_ms": percentile(timings, 0.95),
        "p99_ms": percentile(timings, 0.99),
        "throughput_per_second": round(args.requests / duration, 2),
        "errors": len(failures), "error_rate": round(len(failures) / args.requests, 4),
        "sampled_peak_pg_connections": max(samples), "sample_count": len(samples),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=192)
    parser.add_argument("--concurrency", type=int, default=24)
    parser.add_argument("--pool-size", type=int, default=8)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--sample-ms", type=int, default=20)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if (
        not 1 <= args.concurrency <= args.requests or args.pool_size < 1
        or args.rounds < 1 or args.sample_ms < 1
    ):
        parser.error("Requests, concurrency, pool size, sampling interval and rounds must be positive.")
    url = os.environ["REPAIR_BENCH_DATABASE_URL"]
    observer_url = os.environ.get("REPAIR_BENCH_OBSERVER_URL", url)
    credentials = {
        "username": os.environ.get("REPAIR_BENCH_USERNAME", "employee"),
        "password": os.environ["REPAIR_BENCH_PASSWORD"],
    }
    runs = []
    for round_index in range(args.rounds):
        modes = ("direct", "pool") if round_index % 2 == 0 else ("pool", "direct")
        for mode in modes:
            result = measure(url, observer_url, credentials, mode, args)
            runs.append({"round": round_index + 1, **result})
            print(json.dumps(runs[-1]), flush=True)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "workload": "GET /api/v1/devices?page=1&page_size=20",
        "scope": "one loopback HTTP worker, shared PostgreSQL data, warmup excluded",
        "pool_max_size": args.pool_size, "sample_interval_ms": args.sample_ms, "runs": runs,
    }
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
