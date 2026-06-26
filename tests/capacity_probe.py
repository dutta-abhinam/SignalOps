"""Capacity probe — escalate offered load to find where ingestion p95 crosses 500ms.

Holds each rate for a few seconds and reports p95. Run in-network for the true
backend ceiling (the host Docker proxy saturates far earlier than the backend).
"""
from __future__ import annotations

import asyncio
import os
import random
import time

import httpx

BACKEND = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
RATES = [int(x) for x in os.getenv("RATES", "100,200,400,800,1200,1800").split(",")]
HOLD = float(os.getenv("HOLD", "6"))
TICK = 0.02
MACHINES = [f"L-{i:03d}" for i in range(1, 41)]


def make_event():
    return {
        "event_type": "machine_alert", "machine_id": random.choice(MACHINES),
        "line_id": "LINE-9", "alert_code": "OVERTEMP", "severity": "critical",
        "message": "capacity probe", "metric_name": "temperature_c",
        "metric_value": 120.0, "threshold": 95.0, "required_skill": "mechanical",
        "sla_minutes": 30,
    }


def pct(v, p):
    if not v:
        return 0.0
    s = sorted(v)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


async def main():
    print(f"capacity probe against {BACKEND}; rates={RATES}, hold={HOLD}s each\n")
    limits = httpx.Limits(max_connections=2000, max_keepalive_connections=500)
    crossover = None
    async with httpx.AsyncClient(limits=limits) as client:
        await client.get(f"{BACKEND}/health", timeout=5.0)
        sem = asyncio.Semaphore(3000)

        async def fire(out):
            async with sem:
                t = time.perf_counter()
                ok = False
                try:
                    r = await client.post(f"{BACKEND}/ingest", json=make_event(), timeout=30.0)
                    ok = r.status_code == 200
                except Exception:  # noqa: BLE001
                    ok = False
                out.append(((time.perf_counter() - t) * 1000, ok))

        for rate in RATES:
            results: list[tuple[float, bool]] = []
            tasks: list[asyncio.Task] = []
            budget = 0.0
            t0 = time.perf_counter()
            while time.perf_counter() - t0 < HOLD:
                budget += rate * TICK
                n = int(budget)
                budget -= n
                for _ in range(n):
                    tasks.append(asyncio.create_task(fire(results)))
                await asyncio.sleep(TICK)
            await asyncio.gather(*tasks, return_exceptions=True)
            lat = [r[0] for r in results if r[1]]
            errs = sum(1 for r in results if not r[1])
            processed = len(lat) / HOLD
            p95 = pct(lat, 95)
            mark = "  <-- p95 > 500ms" if p95 > 500 else ""
            print(f"  offered {rate:5}/s  processed {processed:6.0f}/s  "
                  f"p50={pct(lat,50):6.1f}  p95={p95:7.1f}  p99={pct(lat,99):7.1f}ms  "
                  f"err={errs}{mark}")
            if p95 > 500 and crossover is None:
                crossover = rate
            await asyncio.sleep(2)  # let the queue drain between steps

    print()
    if crossover:
        print(f"==> ingestion p95 first crosses 500ms at ~{crossover} events/sec offered")
    else:
        print(f"==> p95 stayed under 500ms through {RATES[-1]}/s — raise RATES to find the ceiling")


if __name__ == "__main__":
    asyncio.run(main())
