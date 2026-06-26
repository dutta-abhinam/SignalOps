"""Quick latency benchmark for the recommendation engine and hybrid search.

Calls each endpoint N times and reports p50/p95/p99 (and the server-measured
per-stage latency the endpoints return in their JSON).

Usage:
    python tests/benchmark.py                 # 100 calls each, localhost
    BACKEND_URL=http://host:8000 N=200 python tests/benchmark.py
"""
from __future__ import annotations

import os
import statistics
import time

import httpx

BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
N = int(os.getenv("N", "100"))

QUERIES = [
    "temperature anomaly on the press line",
    "recurring surface scratches quality defect",
    "vibration alert bearing replacement",
    "hydraulic seal pressure drop",
    "weld porosity inspection",
]


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1))))
    return s[k]


def _report(name: str, wall: list[float], server: dict[str, list[float]]) -> None:
    print(f"\n=== {name} — {len(wall)} calls ===")
    print(f"  end-to-end wall (incl. HTTP):  "
          f"p50={_pct(wall, 50):.1f}ms  p95={_pct(wall, 95):.1f}ms  "
          f"p99={_pct(wall, 99):.1f}ms  mean={statistics.mean(wall):.1f}ms")
    for stage, vals in server.items():
        print(f"  server stage '{stage}':  "
              f"p50={_pct(vals, 50):.2f}ms  p95={_pct(vals, 95):.2f}ms")


def bench_recommendations(client: httpx.Client) -> None:
    wall: list[float] = []
    server: dict[str, list[float]] = {}
    for _ in range(N):
        t0 = time.perf_counter()
        r = client.get(f"{BACKEND_URL}/recommendations", params={"top_n": 5}, timeout=10.0)
        wall.append((time.perf_counter() - t0) * 1000)
        r.raise_for_status()
        for stage, val in r.json().get("latency_ms", {}).items():
            server.setdefault(stage, []).append(val)
    _report("RECOMMENDATIONS  (target: <100ms total)", wall, server)


def bench_search(client: httpx.Client) -> None:
    wall: list[float] = []
    server: dict[str, list[float]] = {}
    for i in range(N):
        q = QUERIES[i % len(QUERIES)]
        t0 = time.perf_counter()
        r = client.get(f"{BACKEND_URL}/search", params={"q": q, "limit": 10}, timeout=10.0)
        wall.append((time.perf_counter() - t0) * 1000)
        r.raise_for_status()
        for stage, val in r.json().get("latency_ms", {}).items():
            server.setdefault(stage, []).append(val)
    _report("HYBRID SEARCH", wall, server)


def main() -> None:
    print(f"benchmarking {BACKEND_URL} with N={N} per endpoint")
    with httpx.Client() as client:
        # Warm up (JIT caches, connection pool, BM25 corpus).
        for _ in range(5):
            client.get(f"{BACKEND_URL}/recommendations", timeout=10.0)
            client.get(f"{BACKEND_URL}/search", params={"q": "warmup"}, timeout=10.0)
        bench_recommendations(client)
        bench_search(client)


if __name__ == "__main__":
    main()
