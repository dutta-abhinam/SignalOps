"""Concurrent load test for the recommendation engine.

Fires `TOTAL` requests across `CONC` concurrent clients and reports throughput
plus wall-clock and server-measured latency percentiles. The gap between the two
isolates transport/queue overhead from actual handler time.

Run from the host (goes through Docker Desktop's port proxy on Windows):
    CONC=25 TOTAL=600 python tests/loadtest.py

Run inside the Docker network (true backend perf, no host-proxy tax):
    docker compose cp tests/loadtest.py generator:/tmp/loadtest.py
    docker compose exec -e BACKEND_URL=http://backend:8000 -e CONC=25 -e TOTAL=600 \
        generator python /tmp/loadtest.py
"""
from __future__ import annotations

import asyncio
import os
import time

import httpx

BASE = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
CONC = int(os.getenv("CONC", "25"))
TOTAL = int(os.getenv("TOTAL", "600"))
PATH = os.getenv("PATH_UNDER_TEST", "/recommendations")


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    k = min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))
    return s[k]


async def worker(client, queue, wall, server):
    while True:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            return
        t = time.perf_counter()
        r = await client.get(f"{BASE}{PATH}", params={"top_n": 5}, timeout=30)
        wall.append((time.perf_counter() - t) * 1000)
        body = r.json()
        if isinstance(body, dict) and "latency_ms" in body:
            server.append(body["latency_ms"]["total"])


async def main():
    queue: asyncio.Queue = asyncio.Queue()
    for i in range(TOTAL):
        queue.put_nowait(i)
    wall: list[float] = []
    server: list[float] = []
    async with httpx.AsyncClient() as client:
        for _ in range(5):  # warm up
            await client.get(f"{BASE}{PATH}", timeout=30)
        t0 = time.perf_counter()
        await asyncio.gather(*[worker(client, queue, wall, server) for _ in range(CONC)])
        dur = time.perf_counter() - t0

    print(f"target={BASE}{PATH} concurrency={CONC} total={TOTAL} "
          f"throughput={TOTAL / dur:.0f} req/s")
    print(f"  wall   p50={pct(wall, 50):.1f} p95={pct(wall, 95):.1f} "
          f"p99={pct(wall, 99):.1f} max={max(wall):.1f}ms")
    if server:
        print(f"  server p50={pct(server, 50):.2f} p95={pct(server, 95):.2f} "
              f"p99={pct(server, 99):.2f} max={max(server):.2f}ms")


if __name__ == "__main__":
    main_coro = main()
    asyncio.run(main_coro)
