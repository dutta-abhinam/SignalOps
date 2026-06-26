"""Low-latency recommendation engine.

Given the current operational state (open issues + technician availability, both
read from Redis), rank the top actions a supervisor should take *right now*.

Score per event::

    score = urgency_weight × impact_score × technician_fit × recency_bonus

- **urgency_weight** — unified urgency level mapped to a numeric weight.
- **impact_score** — event-type base + downstream/correlation + magnitude.
- **technician_fit** — skill match + availability, with contention handling so
  two urgent jobs competing for one technician are ranked realistically.
- **recency_bonus** — exponential decay on event age (fresher = more relevant).

Performance note: scoring runs **directly off the raw Redis dicts** — events are
validated once at ingest, so re-building a Pydantic model per open event on every
ranking call would be wasted work. Pydantic models are only constructed for the
final top-N. This keeps scoring roughly linear-but-cheap in the open-issue count.
Per-stage latency (redis_fetch, scoring, total) is logged.
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone

from logging_config import get_logger
from models import URGENCY_WEIGHT, Recommendation, RecommendationResponse

logger = get_logger(__name__)

# Event-type base impact (downstream blast radius of the issue type).
_IMPACT_BASE: dict[str, float] = {
    "machine_alert": 1.5,
    "quality_flag": 1.3,
    "maintenance_request": 1.2,
    "spare_part_update": 1.0,
}

# Events that consume a technician when acted on.
_DISPATCH_TYPES = {"maintenance_request", "machine_alert"}

_RECENCY_HALFLIFE_MIN = 30.0  # recency_bonus halves roughly every 30 minutes

# Field-level urgency maps (mirror the model methods, kept in sync by tests).
_SEVERITY_URGENCY = {"info": "low", "warning": "high", "critical": "critical"}
_PRIORITY_URGENCY = {"low": "low", "medium": "medium", "high": "high", "urgent": "critical"}


# --------------------------------------------------------------------------- #
# Raw-dict scoring primitives (no Pydantic on the hot path)
# --------------------------------------------------------------------------- #
def _parse_ts(s) -> datetime:
    if not s:
        return datetime.now(timezone.utc)
    try:
        ts = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return datetime.now(timezone.utc)
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _urgency(raw: dict) -> str:
    et = raw.get("event_type")
    if et == "machine_alert":
        return _SEVERITY_URGENCY.get(raw.get("severity", "warning"), "high")
    if et == "maintenance_request":
        return _PRIORITY_URGENCY.get(raw.get("priority", "medium"), "medium")
    if et == "quality_flag":
        r = raw.get("defect_rate", 0.0)
        return "critical" if r >= 0.20 else "high" if r >= 0.10 else "medium" if r >= 0.05 else "low"
    if et == "spare_part_update":
        oh = raw.get("quantity_on_hand", 1)
        return "critical" if oh == 0 else "high" if oh <= raw.get("reorder_threshold", 5) else "low"
    return "low"


def _is_actionable(raw: dict) -> bool:
    et = raw.get("event_type")
    if et == "machine_alert":
        return raw.get("severity") != "info" and not raw.get("resolved", False)
    if et == "maintenance_request":
        return not raw.get("resolved", False) and raw.get("assigned_technician") is None
    if et == "quality_flag":
        return not raw.get("resolved", False) and raw.get("defect_rate", 0.0) >= 0.05
    if et == "spare_part_update":
        return raw.get("quantity_on_hand", 1) <= raw.get("reorder_threshold", 5)
    return False


def _impact(raw: dict) -> float:
    et = raw.get("event_type")
    score = _IMPACT_BASE.get(et, 1.0)
    if raw.get("correlation_id") is not None:
        score += 0.5
    if et == "machine_alert" and raw.get("severity") == "critical":
        score += 0.3
    elif et == "quality_flag":
        score += min(0.5, raw.get("defect_rate", 0.0) * 2.0)
    elif et == "spare_part_update" and raw.get("quantity_on_hand", 1) == 0:
        score += 0.4
    return round(score, 4)


def _recency(raw: dict, now: datetime) -> float:
    age = max(0.0, (now - _parse_ts(raw.get("timestamp"))).total_seconds() / 60.0)
    return round(max(0.1, math.exp(-age / _RECENCY_HALFLIFE_MIN)), 4)


def base_priority(raw: dict) -> float:
    """Static priority (urgency × impact), independent of recency/fit.

    Computed at ingest time and stored as the open-issue sorted-set score so the
    hot path can pre-filter to the top candidate window in O(log N + K).
    """
    return round(URGENCY_WEIGHT[_urgency(raw)] * _impact(raw), 4)


def _available_skill_pool(technicians: list[dict]) -> dict[str, list[str]]:
    """Map skill -> available technician names (capacity for that skill)."""
    pool: dict[str, list[str]] = {}
    for t in technicians:
        if t.get("status") != "clock_in":
            continue
        name = t.get("name", t.get("technician_id", "?"))
        for skill in t.get("skills", []):
            pool.setdefault(skill, []).append(name)
    return pool


# --------------------------------------------------------------------------- #
# Ranking (pure, fully unit-testable)
# --------------------------------------------------------------------------- #
def recommend(
    open_events_raw: list[dict],
    technicians: list[dict],
    top_n: int = 5,
    now: datetime | None = None,
) -> list[Recommendation]:
    now = now or datetime.now(timezone.utc)
    # skill -> available technician names; names are popped as they're assigned,
    # so an empty list means "skill exists but fully committed" (contention).
    skill_pool = _available_skill_pool(technicians)

    # Pass 1: cheap per-event scoring (no fit yet) to resolve contention by it.
    provisional: list[tuple] = []
    for raw in open_events_raw:
        if not raw.get("event_type") or not _is_actionable(raw):
            continue
        urg = _urgency(raw)
        uw = URGENCY_WEIGHT[urg]
        imp = _impact(raw)
        rec = _recency(raw, now)
        provisional.append((uw * imp * rec, raw, urg, uw, imp, rec))
    provisional.sort(key=lambda x: x[0], reverse=True)

    # Pass 2: assign technicians greedily to the highest-priority jobs first.
    scored: list[tuple] = []
    for _prio, raw, urg, uw, imp, rec in provisional:
        et = raw["event_type"]
        required_skill = raw.get("required_skill")
        fit, fit_reason = 1.0, "no technician required"
        if et in _DISPATCH_TYPES and required_skill:
            available = skill_pool.get(required_skill, [])
            if available:
                tech = available.pop()
                fit, fit_reason = 1.0, f"{tech} available with '{required_skill}' skill"
            elif required_skill in skill_pool:
                fit = 0.6
                fit_reason = (f"contention: all '{required_skill}' technicians already "
                              f"assigned to higher-priority jobs")
            else:
                fit = 0.4
                fit_reason = f"no available technician with '{required_skill}' skill — escalate"

        score = round(uw * imp * fit * rec, 4)
        factors = {
            "urgency_weight": round(uw, 4), "impact_score": imp,
            "technician_fit": round(fit, 4), "recency_bonus": rec,
        }
        scored.append((score, raw, urg, factors, fit_reason))

    scored.sort(key=lambda x: x[0], reverse=True)

    # Build Pydantic models only for the final top-N.
    top: list[Recommendation] = []
    for rank, (score, raw, urg, factors, fit_reason) in enumerate(scored[:top_n], start=1):
        top.append(Recommendation(
            rank=rank,
            event_id=raw["event_id"],
            event_type=raw["event_type"],
            machine_id=raw.get("machine_id"),
            line_id=raw.get("line_id"),
            urgency=urg,
            score=score,
            factors=factors,
            reason=_build_reason(raw, urg, factors, fit_reason, score),
        ))
    return top


def _build_reason(raw: dict, urgency: str, factors: dict, fit_reason: str, score: float) -> str:
    etype = raw["event_type"].replace("_", " ")
    machine = raw.get("machine_id")
    where = f"machine {machine}" if machine else "the plant"
    if raw.get("line_id"):
        where += f" ({raw['line_id']})"
    chain = ", part of a correlated incident chain" if raw.get("correlation_id") else ""
    cite = f"[event {raw['event_id']}"
    if machine:
        cite += f", machine {machine}"
    cite += "]"
    return (
        f"{urgency.upper()} {etype} on {where}{chain}. {fit_reason}. "
        f"Score {score} = urgency {factors['urgency_weight']} x "
        f"impact {factors['impact_score']} x fit {factors['technician_fit']} x "
        f"recency {factors['recency_bonus']}. {cite}"
    )


async def generate_recommendations(clients, top_n: int = 5) -> RecommendationResponse:
    """Hot-path entry point: fetch state from Redis, score, return top-N."""
    import db  # deferred so recommend() stays importable without DB deps

    t0 = time.perf_counter()
    open_events, technicians, total_open = await db.get_operational_state(clients)
    t_fetch = time.perf_counter()

    recs = recommend(open_events, technicians, top_n=top_n)
    t_score = time.perf_counter()

    latency = {
        "redis_fetch": round((t_fetch - t0) * 1000, 2),
        "scoring": round((t_score - t_fetch) * 1000, 2),
        "total": round((t_score - t0) * 1000, 2),
    }
    logger.info(
        "recommendations generated",
        extra={"stage": "recommend_total", "latency_ms": latency["total"],
               "count": len(recs), "status": "ok"},
    )
    return RecommendationResponse(
        generated_at=datetime.now(timezone.utc),
        open_event_count=total_open,
        latency_ms=latency,
        recommendations=recs,
    )
