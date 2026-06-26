"""Load test for the Nexusolve ingestion + recommendation pipeline.

Three phases:
  1. RAMP   — 1 → 50 events/sec over 60s
  2. HOLD   — 50 events/sec for 30s
  3. BURST  — 200 events/sec for 10s

Measures and prints:
  - p50/p95/p99 ingestion latency (POST /ingest, client wall time)
  - p50/p95/p99 recommendation latency (GET /recommendations; the endpoint also
    reports server-side latency_ms — both are summarised)
  - throughput (events/sec actually processed = successful ingests per wall-second)
  - error rate
  - the offered load (events/sec) at which ingestion p95 first crosses 500ms

Run from the host (goes through Docker Desktop's port proxy on Windows):
    python tests/load_test.py

Run inside the Docker network (true backend perf, no host-proxy tax):
    docker compose cp tests/load_test.py generator:/tmp/load_test.py
    docker compose exec -e BACKEND_URL=http://backend:8000 generator python /tmp/load_test.py
"""
from __future__ import annotations

import asyncio
import os
import random
import time
from collections import defaultdict

import httpx

BACKEND = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
TICK = 0.05  # scheduler granularity (seconds)
REC_SAMPLE_INTERVAL = 0.25  # how often to probe /recommendations

MACHINES = [f"L-{i:03d}" for i in range(1, 41)]
ALERT_CODES = ["OVERTEMP", "VIBRATION", "PRESSURE_DROP", "MOTOR_FAULT"]
SKILLS = ["mechanical", "electrical", "hydraulic", "calibration", "welding"]


def make_event() -> dict:
    """A valid, mostly-actionable event so recommendations keep updating."""
    m = random.choice(MACHINES)
    roll = random.random()
    if roll < 0.6:
        sev = random.choices(["warning", "critical", "info"], weights=[5, 3, 2])[0]
        return {
            "event_type": "machine_alert", "machine_id": m, "line_id": "LINE-9",
            "alert_code": random.choice(ALERT_CODES), "severity": sev,
            "message": "load-test synthetic alert, metric crossed threshold",
            "metric_name": "temperature_c", "metric_value": 120.0, "threshold": 95.0,
            "required_skill": random.choice(SKILLS) if sev != "info" else None,
            "sla_minutes": 30,
        }
    if roll < 0.85:
        return {
            "event_type": "maintenance_request", "machine_id": m, "line_id": "LINE-9",
            "requested_by": "loadtest", "priority": random.choice(["high", "urgent", "medium"]),
            "description": "load-test maintenance", "required_skill": random.choice(SKILLS),
            "sla_minutes": 60,
        }
    return {
        "event_type": "quality_flag", "machine_id": m, "line_id": "LINE-9",
        "batch_id": f"B-{random.randint(1000, 9999)}", "defect_type": "surface_scratch",
        "defect_rate": round(random.uniform(0.05, 0.25), 3), "inspector": "loadtest",
    }


def _strip_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))
    return s[k]


def target_rate(elapsed: float) -> float | None:
    """Offered events/sec as a function of elapsed seconds; None = finished."""
    if elapsed < 60:                      # Phase 1: ramp 1 -> 50 over 60s
        return 1 + (50 - 1) * (elapsed / 60)
    if elapsed < 90:                      # Phase 2: hold 50 for 30s
        return 50.0
    if elapsed < 100:                     # Phase 3: burst 200 for 10s
        return 200.0
    return None


# Per-request record: (elapsed_at_send, offered_rate, latency_ms, ok)
ingest_records: list[tuple[float, float, float, bool]] = []
rec_records: list[tuple[float, float, bool]] = []          # (elapsed, wall_ms, ok)
rec_server: list[float] = []                               # server total latency_ms


async def send_one(client, sem, t0, offered_rate):
    async with sem:
        body = _strip_none(make_event())
        send_t = time.perf_counter()
        ok = False
        try:
            r = await client.post(f"{BACKEND}/ingest", json=body, timeout=30.0)
            ok = r.status_code == 200
        except Exception:  # noqa: BLE001
            ok = False
        lat = (time.perf_counter() - send_t) * 1000
        ingest_records.append((send_t - t0, offered_rate, lat, ok))


async def sample_recommendations(client, t0, stop: asyncio.Event):
    while not stop.is_set():
        send_t = time.perf_counter()
        ok = False
        try:
            r = await client.get(f"{BACKEND}/recommendations", timeout=30.0)
            ok = r.status_code == 200
            if ok:
                rec_server.append(r.json()["latency_ms"]["total"])
        except Exception:  # noqa: BLE001
            ok = False
        rec_records.append((send_t - t0, (time.perf_counter() - send_t) * 1000, ok))
        await asyncio.sleep(REC_SAMPLE_INTERVAL)


async def main():
    print(f"load test against {BACKEND}")
    print("phases: ramp 1->50/s (60s), hold 50/s (30s), burst 200/s (10s)\n")
    limits = httpx.Limits(max_connections=1000, max_keepalive_connections=300)
    async with httpx.AsyncClient(limits=limits) as client:
        # warm up
        for _ in range(5):
            try:
                await client.get(f"{BACKEND}/health", timeout=5.0)
            except Exception:  # noqa: BLE001
                pass

        sem = asyncio.Semaphore(800)  # cap in-flight; backpressure shows as latency
        stop = asyncio.Event()
        t0 = time.perf_counter()
        rec_task = asyncio.create_task(sample_recommendations(client, t0, stop))
        pending: list[asyncio.Task] = []

        budget = 0.0
        last_report = 0.0
        while True:
            elapsed = time.perf_counter() - t0
            rate = target_rate(elapsed)
            if rate is None:
                break
            budget += rate * TICK
            n = int(budget)
            budget -= n
            for _ in range(n):
                pending.append(asyncio.create_task(send_one(client, sem, t0, rate)))
            if elapsed - last_report >= 10:
                last_report = elapsed
                done = sum(1 for p in pending if p.done())
                print(f"  t={elapsed:5.1f}s  offered={rate:6.1f}/s  "
                      f"sent={len(pending)}  completed={done}")
            await asyncio.sleep(TICK)

        print("\ndraining in-flight requests…")
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        stop.set()
        await rec_task

    _report()


def _phase_slice(records, lo, hi):
    return [r for r in records if lo <= r[0] < hi]


def _report():
    total = len(ingest_records)
    ok = sum(1 for r in ingest_records if r[3])
    errors = total - ok
    lat_all = [r[2] for r in ingest_records if r[3]]

    print("\n" + "=" * 64)
    print("RESULTS")
    print("=" * 64)
    print(f"total ingest requests : {total}")
    print(f"successful            : {ok}")
    print(f"errors               : {errors}  ({100*errors/max(1,total):.2f}% error rate)")

    print("\n-- ingestion latency (client wall, successful) --")
    print(f"  p50={pct(lat_all,50):.1f}ms  p95={pct(lat_all,95):.1f}ms  "
          f"p99={pct(lat_all,99):.1f}ms  max={max(lat_all or [0]):.1f}ms")

    for name, lo, hi in [("RAMP", 0, 60), ("HOLD", 60, 90), ("BURST", 90, 100)]:
        sl = [r[2] for r in _phase_slice(ingest_records, lo, hi) if r[3]]
        n = len(_phase_slice(ingest_records, lo, hi))
        if sl:
            print(f"  [{name:5}] n={n:5}  p50={pct(sl,50):6.1f}  "
                  f"p95={pct(sl,95):7.1f}  p99={pct(sl,99):7.1f}ms")

    print("\n-- recommendation latency --")
    rec_wall = [r[1] for r in rec_records if r[2]]
    print(f"  client wall : p50={pct(rec_wall,50):.1f}ms  p95={pct(rec_wall,95):.1f}ms  "
          f"p99={pct(rec_wall,99):.1f}ms")
    if rec_server:
        print(f"  server-side : p50={pct(rec_server,50):.2f}ms  p95={pct(rec_server,95):.2f}ms  "
              f"p99={pct(rec_server,99):.2f}ms")

    # Throughput: successful ingests per wall-second.
    per_sec = defaultdict(int)
    for elapsed, _rate, _lat, okk in ingest_records:
        if okk:
            per_sec[int(elapsed)] += 1
    if per_sec:
        peak = max(per_sec.values())
        hold = [v for s, v in per_sec.items() if 60 <= s < 90]
        burst = [v for s, v in per_sec.items() if 90 <= s < 100]
        print("\n-- throughput (events/sec actually processed) --")
        print(f"  peak sustained 1s : {peak}/s")
        if hold:
            print(f"  hold phase mean   : {sum(hold)/len(hold):.1f}/s (offered 50/s)")
        if burst:
            print(f"  burst phase mean  : {sum(burst)/len(burst):.1f}/s (offered 200/s)")

    # Where does p95 cross 500ms? Bucket the ramp by offered rate.
    print("\n-- ingestion p95 vs offered load (ramp phase, 5/s buckets) --")
    buckets = defaultdict(list)
    for elapsed, rate, lat, okk in ingest_records:
        if okk and elapsed < 90:  # ramp + hold
            buckets[int(rate // 5) * 5].append(lat)
    crossover = None
    for rate in sorted(buckets):
        vals = buckets[rate]
        if len(vals) < 15:
            continue
        p95 = pct(vals, 95)
        mark = "  <-- p95 > 500ms" if p95 > 500 else ""
        print(f"  ~{rate:3d}-{rate+5:3d}/s  n={len(vals):4d}  p95={p95:7.1f}ms{mark}")
        if p95 > 500 and crossover is None:
            crossover = rate
    print("\n" + "=" * 64)
    if crossover is not None:
        print(f"p95 ingestion latency first crosses 500ms at ~{crossover}-{crossover+5} events/sec")
    else:
        print("p95 ingestion latency stayed under 500ms across the ramp/hold; "
              "see BURST phase above for behaviour at 200/s")
    print("=" * 64)


if __name__ == "__main__":
    asyncio.run(main())
