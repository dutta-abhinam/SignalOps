"""Unit tests for the event schemas — pure Python, no running services needed.

Run with:  pytest tests/test_models.py
"""
import uuid

import pytest
from pydantic import TypeAdapter, ValidationError

from models import (
    AnyEvent,
    EVENT_MODELS,
    MachineAlert,
    MaintenanceRequest,
    QualityFlag,
    SparePartUpdate,
    TechnicianShift,
    parse_event,
)

ANY_EVENT = TypeAdapter(AnyEvent)


def test_machine_id_is_normalised():
    alert = MachineAlert(machine_id="  m-001 ", alert_code="OVERTEMP", message="hot")
    assert alert.machine_id == "M-001"


def test_blank_machine_id_rejected():
    with pytest.raises(ValidationError):
        MachineAlert(machine_id="   ", alert_code="X", message="m")


def test_metric_value_requires_name():
    with pytest.raises(ValidationError):
        MachineAlert(machine_id="M-1", alert_code="X", message="m", metric_value=42.0)


def test_defect_rate_bounds():
    with pytest.raises(ValidationError):
        QualityFlag(machine_id="M-1", batch_id="B-1", defect_type="d",
                    defect_rate=1.5, inspector="i")


def test_spare_part_delta_nonzero():
    with pytest.raises(ValidationError):
        SparePartUpdate(part_id="P-1", part_name="bearing", warehouse="WH-A",
                        quantity_delta=0, quantity_on_hand=5)


def test_technician_shift_window():
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc)
    with pytest.raises(ValidationError):
        TechnicianShift(technician_id="T-1", name="Asha", shift="morning",
                        zone="assembly", status="clock_out",
                        start_time=now, end_time=now - dt.timedelta(hours=1))


@pytest.mark.parametrize("etype,model", list(EVENT_MODELS.items()))
def test_registry_event_type_matches(etype, model):
    # The default event_type on each model equals its registry key.
    assert model.model_fields["event_type"].default.value == etype


def test_discriminated_union_dispatch():
    data = {
        "event_type": "maintenance_request",
        "machine_id": "M-7",
        "requested_by": "Ravi",
        "description": "replace belt",
    }
    event = ANY_EVENT.validate_python(data)
    assert isinstance(event, MaintenanceRequest)
    assert event.priority.value == "medium"  # default applied


def test_parse_event_roundtrip():
    original = QualityFlag(machine_id="M-3", batch_id="B-9", defect_type="scratch",
                           defect_rate=0.05, inspector="Mei")
    dumped = original.model_dump(mode="json")
    restored = parse_event(dumped)
    assert isinstance(restored, QualityFlag)
    assert restored.event_id == original.event_id
    assert restored.defect_rate == 0.05


def test_parse_event_unknown_type():
    with pytest.raises(ValueError):
        parse_event({"event_type": "nope"})


def test_searchable_text_is_focused():
    alert = MachineAlert(machine_id="M-2", alert_code="VIBRATION", severity="critical",
                         message="too shaky", metric_name="vibration_mm_s",
                         metric_value=9.1, threshold=7.0)
    text = alert.searchable_text()
    assert "VIBRATION" in text
    assert "M-2" in text
    assert "vibration_mm_s" in text
