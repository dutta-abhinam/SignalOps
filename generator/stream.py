"""Synthetic event stream generator for Nexusolve.

Emits randomised events to the backend ``/ingest`` endpoint every 0.5-3s, with
deliberate complexity the recommendation engine is meant to handle:

* **single**       — one standalone event.
* **burst**        — a rapid salvo (incident spike).
* **chain**        — a correlated incident: critical temperature alert ->
                     related quality flag -> urgent maintenance -> spare-part
                     consumption, all sharing one ``correlation_id``.
* **conflict**     — two URGENT maintenance jobs needing the SAME scarce skill,
                     so they compete for one technician (conflicting priorities).
* **noise**        — low-value events (info alerts, routine restocks) that should
                     be correctly de-prioritised by the ranker.

On startup it seeds a roster of technicians (clock_in with skills) so the
operational state has availability to reason about.
"""
from __future__ import annotations

import asyncio
import os
import random
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx

BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
MIN_INTERVAL = float(os.getenv("MIN_INTERVAL", "0.5"))
MAX_INTERVAL = float(os.getenv("MAX_INTERVAL", "3.0"))

SKILLS = ["mechanical", "electrical", "hydraulic", "calibration", "welding"]
LINES = ["LINE-1", "LINE-2", "LINE-3", "LINE-4"]
ZONES = {"LINE-1": "assembly", "LINE-2": "press", "LINE-3": "weld", "LINE-4": "paint"}

# Machines mapped deterministically to lines.
MACHINES = [f"M-{i:03d}" for i in range(1, 21)]


def machine_line(machine: str) -> str:
    idx = int(machine.split("-")[1])
    return LINES[idx % len(LINES)]


# Technician roster: id -> (name, skills, zone).
TECHNICIANS = [
    ("T-001", "Asha", ["mechanical", "hydraulic"], "press"),
    ("T-002", "Ravi", ["electrical", "calibration"], "assembly"),
    ("T-003", "Lena", ["welding", "mechanical"], "weld"),
    ("T-004", "Omar", ["hydraulic", "calibration"], "paint"),
    ("T-005", "Mei", ["electrical", "mechanical"], "press"),
    ("T-006", "Carlos", ["welding", "hydraulic"], "weld"),
]

ALERT_CODES = ["OVERTEMP", "VIBRATION", "PRESSURE_DROP", "MOTOR_FAULT", "JAM"]
DEFECTS = ["surface_scratch", "dimension_out_of_spec", "weld_porosity", "miscolor"]
PARTS = [
    ("P-100", "bearing"), ("P-101", "drive belt"), ("P-102", "hydraulic seal"),
    ("P-103", "coolant pump"), ("P-104", "servo motor"), ("P-105", "filter cartridge"),
]

# Free-text fragments so semantic / BM25 search has signal to retrieve on.
ALERT_NOTES = [
    "operator reports loud grinding noise near the spindle",
    "temperature climbing steadily over the last hour, coolant flow looks low",
    "intermittent vibration spikes correlated with high-speed passes",
    "pressure sensor reading erratic, suspect a failing hydraulic seal",
    "motor drawing excess current, smells of burning insulation",
]
QUALITY_NOTES = [
    "recurring surface scratches on the left edge of the panel",
    "dimensional drift beyond tolerance after tool change",
    "weld porosity visible under magnification on the seam",
    "colour mismatch against reference swatch on this batch",
]
MAINT_NOTES = [
    "replace worn bearing and re-align the shaft",
    "recalibrate the press after repeated dimension failures",
    "inspect hydraulic circuit for leaks and top up fluid",
    "swap the servo motor flagged by the overcurrent alert",
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _strip(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


# --------------------------------------------------------------------------- #
# Event factories
# --------------------------------------------------------------------------- #
def technician_event(tech: tuple, status: str = "clock_in") -> dict:
    tid, name, skills, zone = tech
    return _strip({
        "event_type": "technician_shift",
        "technician_id": tid,
        "name": name,
        "shift": random.choice(["morning", "afternoon", "night"]),
        "zone": zone,
        "status": status,
        "skills": skills,
        "start_time": _now(),
    })


def machine_alert(machine, *, severity=None, corr=None, skill=None, code=None) -> dict:
    metric_name, value, threshold = random.choice([
        ("temperature_c", round(random.uniform(70, 130), 1), 95.0),
        ("vibration_mm_s", round(random.uniform(2, 12), 2), 7.0),
        ("pressure_bar", round(random.uniform(1, 9), 2), 3.0),
    ])
    sev = severity or random.choices(["info", "warning", "critical"], weights=[3, 5, 2])[0]
    return _strip({
        "event_type": "machine_alert",
        "machine_id": machine,
        "line_id": machine_line(machine),
        "correlation_id": corr,
        "alert_code": code or random.choice(ALERT_CODES),
        "severity": sev,
        "message": f"{metric_name} reading {value} crossed threshold {threshold}",
        "metric_name": metric_name,
        "metric_value": value,
        "threshold": threshold,
        "required_skill": skill if sev != "info" else None,
        "notes": random.choice(ALERT_NOTES),
        "sla_minutes": 30 if sev == "critical" else 120,
    })


def maintenance_request(machine, *, priority=None, corr=None, skill=None) -> dict:
    tech = random.choice(TECHNICIANS)
    return _strip({
        "event_type": "maintenance_request",
        "machine_id": machine,
        "line_id": machine_line(machine),
        "correlation_id": corr,
        "requested_by": tech[1],
        "priority": priority or random.choice(["low", "medium", "high", "urgent"]),
        "description": random.choice(MAINT_NOTES),
        "required_skill": skill or random.choice(SKILLS),
        "estimated_minutes": random.choice([30, 45, 60, 90]),
        "due_by": (datetime.now(timezone.utc) + timedelta(hours=random.randint(1, 24))).isoformat(),
        "notes": "supervisor flagged for prompt attention",
        "sla_minutes": 60,
    })


def quality_flag(machine, *, corr=None, high=False) -> dict:
    rate = round(random.uniform(0.10, 0.30), 3) if high else round(random.uniform(0.0, 0.12), 3)
    return _strip({
        "event_type": "quality_flag",
        "machine_id": machine,
        "line_id": machine_line(machine),
        "correlation_id": corr,
        "batch_id": f"B-{random.randint(1000, 9999)}",
        "defect_type": random.choice(DEFECTS),
        "defect_rate": rate,
        "inspector": random.choice(TECHNICIANS)[1],
        "inspection_comment": random.choice(QUALITY_NOTES),
        "sla_minutes": 90,
    })


def spare_part_update(machine=None, *, consume=False, corr=None, low=False) -> dict:
    part = random.choice(PARTS)
    delta = -random.randint(1, 4) if consume else random.randint(-3, 10)
    on_hand = random.randint(0, 4) if low else max(0, random.randint(5, 50) + delta)
    return _strip({
        "event_type": "spare_part_update",
        "machine_id": machine,
        "line_id": machine_line(machine) if machine else None,
        "correlation_id": corr,
        "part_id": part[0],
        "part_name": part[1],
        "warehouse": random.choice(["WH-A", "WH-B", "WH-C"]),
        "quantity_delta": delta,
        "quantity_on_hand": on_hand,
        "reorder_threshold": 5,
        "lead_time_days": random.choice([3, 7, 14]),
    })


def random_single() -> dict:
    machine = random.choice(MACHINES)
    factory = random.choices(
        [
            lambda: machine_alert(machine),
            lambda: maintenance_request(machine),
            lambda: quality_flag(machine),
            lambda: spare_part_update(machine),
        ],
        weights=[4, 2, 3, 2],
    )[0]
    return factory()


def correlated_chain() -> list[dict]:
    """Temperature alert -> quality flag -> urgent maintenance -> spare consume."""
    machine = random.choice(MACHINES)
    corr = str(uuid4())
    skill = random.choice(SKILLS)
    return [
        machine_alert(machine, severity="critical", corr=corr, skill=skill, code="OVERTEMP"),
        quality_flag(machine, corr=corr, high=True),
        maintenance_request(machine, priority="urgent", corr=corr, skill=skill),
        spare_part_update(machine, consume=True, corr=corr),
    ]


def conflict_scenario() -> list[dict]:
    """Two urgent jobs needing the same scarce skill -> compete for one tech."""
    skill = random.choice(SKILLS)
    m1, m2 = random.sample(MACHINES, 2)
    return [
        maintenance_request(m1, priority="urgent", skill=skill),
        maintenance_request(m2, priority="urgent", skill=skill),
    ]


def noise_events() -> list[dict]:
    """Low-value events that should be de-prioritised by the ranker."""
    machine = random.choice(MACHINES)
    return [
        machine_alert(machine, severity="info"),
        spare_part_update(machine, consume=False),  # routine restock
    ]


# --------------------------------------------------------------------------- #
# Emission
# --------------------------------------------------------------------------- #
async def send(client: httpx.AsyncClient, event: dict) -> None:
    try:
        resp = await client.post(f"{BACKEND_URL}/ingest", json=event, timeout=10.0)
        marker = "ok" if resp.status_code == 200 else f"http {resp.status_code}: {resp.text[:120]}"
        print(f"[{_now()}] -> {event['event_type']:<20} {marker}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[{_now()}] -> {event['event_type']:<20} FAILED: {exc}", flush=True)


async def wait_for_backend(client: httpx.AsyncClient, retries: int = 60) -> None:
    for _ in range(retries):
        try:
            if (await client.get(f"{BACKEND_URL}/health", timeout=5.0)).status_code == 200:
                print(f"[{_now()}] backend is up", flush=True)
                return
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(2.0)
    print(f"[{_now()}] backend never became healthy; emitting anyway", flush=True)


async def seed_technicians(client: httpx.AsyncClient) -> None:
    print(f"[{_now()}] seeding {len(TECHNICIANS)} technicians", flush=True)
    for tech in TECHNICIANS:
        await send(client, technician_event(tech, status="clock_in"))


async def main() -> None:
    async with httpx.AsyncClient() as client:
        await wait_for_backend(client)
        await seed_technicians(client)
        print(f"[{_now()}] streaming events to {BACKEND_URL}/ingest", flush=True)
        while True:
            roll = random.random()
            if roll < 0.10:
                size = random.randint(5, 12)
                print(f"[{_now()}] == BURST x{size} ==", flush=True)
                await asyncio.gather(*(send(client, random_single()) for _ in range(size)))
            elif roll < 0.24:
                print(f"[{_now()}] == CHAIN ==", flush=True)
                for event in correlated_chain():
                    await send(client, event)
                    await asyncio.sleep(random.uniform(0.1, 0.4))
            elif roll < 0.32:
                print(f"[{_now()}] == CONFLICT ==", flush=True)
                for event in conflict_scenario():
                    await send(client, event)
            elif roll < 0.42:
                print(f"[{_now()}] == NOISE ==", flush=True)
                for event in noise_events():
                    await send(client, event)
            else:
                await send(client, random_single())

            # Occasionally refresh technician availability (shift changes).
            if random.random() < 0.05:
                tech = random.choice(TECHNICIANS)
                await send(client, technician_event(
                    tech, status=random.choice(["clock_in", "break", "clock_out"])))

            await asyncio.sleep(random.uniform(MIN_INTERVAL, MAX_INTERVAL))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nstopped", flush=True)
