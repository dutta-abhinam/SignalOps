"""Scale test for the recommendation engine.

Injects synthetic *open issues* (distinct machine_ids -> distinct open-issue keys)
in increments and measures the server-reported ranking latency at each level, so
we can see where per-event Pydantic parsing + scoring starts to bend the curve.

Server-measured `latency_ms` is captured inside the container, so it is immune to
the Windows Docker host-proxy tax — run this straight from the host.

    python tests/scaletest.py
"""
from __future__ import annotations

import asyncio
import os

import httpx

BASE = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
TARGETS = [int(x) for x in os.getenv("TARGETS", "500,1000,2000,3000").split(",")]
CALLS = int(os.getenv("CALLS", "60"))
BATCH = 250


def make_alert(i: int) -> dict:
    return {
        "event_type": "machine_alert",
        "machine_id": f"S-{i:05d}",
        "line_id": "LINE-9",
        "alert_code": "OVERTEMP",
        "severity": "critical",
        "message": f"temperature_c reading {120 + i % 30} crossed threshold 95.0",
        "metric_name": "temperature_c",
        "metric_value": 120.0 + (i % 30),
        "threshold": 95.0,
        "notes": "scale-test synthetic open issue for ranking load curve",
        "sla_minutes": 30,
    }


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    k = min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))
    return s[k]


async def inject(client: httpx.AsyncClient, start: int, count: int) -> None:
    end = start + count
    for s in range(start, end, BATCH):
        events = [make_alert(i) for i in range(s, min(s + BATCH, end))]
        r = await client.post(f"{BASE}/ingest/batch", json={"events": events}, timeout=180)
        r.raise_for_status()


async def measure(client: httpx.AsyncClient) -> dict[str, list[float]]:
    out = {"redis_fetch": [], "scoring": [], "total": []}
    for _ in range(CALLS):
        r = await client.get(f"{BASE}/recommendations", params={"top_n": 5}, timeout=30)
        lat = r.json()["latency_ms"]
        for k in out:
            out[k].append(lat[k])
    return out


async def main() -> None:
    print(f"scale test against {BASE}; targets={TARGETS}, {CALLS} calls each\n")
    print(f"{'open_issues':>11} | {'fetch p50/p95':>16} | {'score p50/p95':>16} | {'total p50/p95':>16}")
    print("-" * 72)
    async with httpx.AsyncClient() as client:
        injected = 0
        for target in TARGETS:
            if target > injected:
                await inject(client, injected, target - injected)
                injected = target
            state = (await client.get(f"{BASE}/state", timeout=60)).json()
            n = state["open_issue_count"]
            for _ in range(3):  # warm
                await client.get(f"{BASE}/recommendations", timeout=30)
            m = await measure(client)
            print(f"{n:>11} | "
                  f"{pct(m['redis_fetch'],50):6.1f}/{pct(m['redis_fetch'],95):6.1f} | "
                  f"{pct(m['scoring'],50):6.1f}/{pct(m['scoring'],95):6.1f} | "
                  f"{pct(m['total'],50):6.1f}/{pct(m['total'],95):6.1f}  (ms)")


if __name__ == "__main__":
    asyncio.run(main())
