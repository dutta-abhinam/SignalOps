"""Unit tests for the recommendation scoring logic — pure Python, no services.

Run with:  pytest tests/test_ranking.py
"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from ranking import recommend

NOW = datetime(2026, 6, 25, 12, 0, 0, tzinfo=timezone.utc)


def _alert(machine, severity, skill=None, corr=None, ts=NOW):
    return {
        "event_type": "machine_alert", "event_id": str(uuid4()),
        "timestamp": ts.isoformat(), "machine_id": machine, "line_id": "LINE-2",
        "correlation_id": corr, "alert_code": "OVERTEMP", "severity": severity,
        "message": "temp high", "metric_name": "temperature_c", "metric_value": 120.0,
        "threshold": 95.0, "required_skill": skill, "resolved": False, "sla_minutes": 30,
    }


def _maint(machine, priority, skill, ts=NOW):
    return {
        "event_type": "maintenance_request", "event_id": str(uuid4()),
        "timestamp": ts.isoformat(), "machine_id": machine, "line_id": "LINE-2",
        "requested_by": "Asha", "priority": priority, "description": "fix it",
        "required_skill": skill, "resolved": False, "assigned_technician": None,
        "sla_minutes": 60,
    }


def _tech(tid, name, skills, status="clock_in"):
    return {
        "event_type": "technician_shift", "technician_id": tid, "name": name,
        "skills": skills, "status": status, "zone": "press", "shift": "morning",
    }


def test_critical_outranks_info():
    events = [
        _alert("M-1", "info"),       # noise -> low urgency, not actionable
        _alert("M-2", "critical"),   # should top the list
    ]
    recs = recommend(events, technicians=[], now=NOW)
    assert recs, "expected at least one recommendation"
    assert recs[0].machine_id == "M-2"
    assert recs[0].urgency.value == "critical"


def test_info_alert_is_not_actionable():
    recs = recommend([_alert("M-1", "info")], technicians=[], now=NOW)
    assert recs == []


def test_technician_fit_boosts_when_skilled_tech_available():
    skilled = recommend(
        [_maint("M-1", "urgent", "hydraulic")],
        technicians=[_tech("T-1", "Asha", ["hydraulic"])], now=NOW,
    )[0]
    blocked = recommend(
        [_maint("M-1", "urgent", "hydraulic")],
        technicians=[], now=NOW,
    )[0]
    assert skilled.factors["technician_fit"] == 1.0
    assert blocked.factors["technician_fit"] < 1.0
    assert skilled.score > blocked.score


def test_conflict_two_urgent_one_technician():
    # Two urgent jobs, same skill, only one available technician -> contention.
    events = [_maint("M-1", "urgent", "welding"), _maint("M-2", "urgent", "welding")]
    recs = recommend(events, technicians=[_tech("T-1", "Lena", ["welding"])], now=NOW)
    fits = sorted(r.factors["technician_fit"] for r in recs)
    assert fits == [0.6, 1.0]  # one served, one contended
    # The served job ranks above the contended one.
    assert recs[0].factors["technician_fit"] == 1.0


def test_recency_decays_score():
    fresh = recommend([_alert("M-1", "critical", ts=NOW)], technicians=[], now=NOW)[0]
    old = recommend(
        [_alert("M-1", "critical", ts=NOW - timedelta(hours=3))],
        technicians=[], now=NOW,
    )[0]
    assert fresh.factors["recency_bonus"] > old.factors["recency_bonus"]
    assert fresh.score > old.score


def test_top_n_limit_and_ranks():
    events = [_alert(f"M-{i}", "critical") for i in range(10)]
    recs = recommend(events, technicians=[], now=NOW, top_n=5)
    assert len(recs) == 5
    assert [r.rank for r in recs] == [1, 2, 3, 4, 5]
