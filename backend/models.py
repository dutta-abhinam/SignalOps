"""Pydantic event schemas for the Nexusolve ingestion pipeline.

Five event types flow through the system. They share a common :class:`BaseEvent`
and are accepted at the ingestion endpoint as a discriminated union keyed on the
``event_type`` field.

Beyond storage, the schema carries the signals the recommendation engine ranks
on — a unified :meth:`BaseEvent.urgency`, skill requirements, SLA timers, and
free-text fields for semantic/BM25 search.
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Literal, Union
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, field_validator, model_validator


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class EventType(str, Enum):
    machine_alert = "machine_alert"
    maintenance_request = "maintenance_request"
    quality_flag = "quality_flag"
    spare_part_update = "spare_part_update"
    technician_shift = "technician_shift"


class Severity(str, Enum):
    info = "info"
    warning = "warning"
    critical = "critical"


class Priority(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"
    urgent = "urgent"


class Urgency(str, Enum):
    """Unified urgency level used by the recommendation engine across all types."""
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


# Numeric weight per urgency level (used as the urgency_weight ranking factor).
URGENCY_WEIGHT: dict[str, float] = {
    Urgency.low.value: 1.0,
    Urgency.medium.value: 2.5,
    Urgency.high.value: 4.0,
    Urgency.critical.value: 6.0,
}


class BaseEvent(BaseModel):
    """Fields shared by every event."""

    event_id: UUID = Field(default_factory=uuid4)
    timestamp: datetime = Field(default_factory=_utcnow)
    # Correlation id ties a burst/chain of related events together.
    correlation_id: UUID | None = None
    machine_id: str | None = None
    line_id: str | None = None
    # Free-text operator note — a semantic-search target.
    notes: str | None = None
    # Lifecycle / SLA tracking for "unresolved within SLA" queries.
    resolved: bool = False
    sla_minutes: int | None = None

    @field_validator("machine_id", "line_id")
    @classmethod
    def _normalise_id(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("id field must not be blank")
        return v.upper()

    # ----- ranking / search signals (overridden per type) ----- #
    def urgency(self) -> Urgency:
        return Urgency.low

    def is_actionable(self) -> bool:
        """Whether this event represents an open issue a supervisor may act on."""
        return False

    def free_text(self) -> str:
        """Concatenated free-text fields, used for BM25 / semantic indexing."""
        return self.notes or ""

    def searchable_text(self) -> str:
        """Human-readable text used to build the Qdrant embedding."""
        return self.free_text()


class MachineAlert(BaseEvent):
    event_type: Literal[EventType.machine_alert] = EventType.machine_alert
    machine_id: str
    alert_code: str
    severity: Severity = Severity.warning
    message: str
    metric_name: str | None = None
    metric_value: float | None = None
    threshold: float | None = None
    required_skill: str | None = None

    @model_validator(mode="after")
    def _require_metric_pair(self) -> "MachineAlert":
        if self.metric_value is not None and not self.metric_name:
            raise ValueError("metric_name is required when metric_value is set")
        return self

    def urgency(self) -> Urgency:
        return {
            Severity.info: Urgency.low,
            Severity.warning: Urgency.high,
            Severity.critical: Urgency.critical,
        }[self.severity]

    def is_actionable(self) -> bool:
        return self.severity != Severity.info and not self.resolved

    def free_text(self) -> str:
        return " ".join(filter(None, [self.message, self.notes]))

    def searchable_text(self) -> str:
        bits = [f"machine alert {self.alert_code} severity {self.severity.value}",
                f"on machine {self.machine_id} line {self.line_id}", self.message]
        if self.metric_name is not None:
            bits.append(
                f"metric {self.metric_name}={self.metric_value} threshold {self.threshold}"
            )
        if self.notes:
            bits.append(self.notes)
        return " ; ".join(filter(None, bits))


class MaintenanceRequest(BaseEvent):
    event_type: Literal[EventType.maintenance_request] = EventType.maintenance_request
    machine_id: str
    requested_by: str
    priority: Priority = Priority.medium
    description: str
    due_by: datetime | None = None
    required_skill: str | None = None
    estimated_minutes: int | None = None
    assigned_technician: str | None = None

    def urgency(self) -> Urgency:
        return {
            Priority.low: Urgency.low,
            Priority.medium: Urgency.medium,
            Priority.high: Urgency.high,
            Priority.urgent: Urgency.critical,
        }[self.priority]

    def is_actionable(self) -> bool:
        return not self.resolved and self.assigned_technician is None

    def free_text(self) -> str:
        return " ".join(filter(None, [self.description, self.notes]))

    def searchable_text(self) -> str:
        return (
            f"maintenance request priority {self.priority.value} "
            f"for machine {self.machine_id} line {self.line_id} "
            f"skill {self.required_skill} requested by {self.requested_by}: "
            f"{self.description} {self.notes or ''}"
        ).strip()


class QualityFlag(BaseEvent):
    event_type: Literal[EventType.quality_flag] = EventType.quality_flag
    machine_id: str
    batch_id: str
    defect_type: str
    defect_rate: float = Field(ge=0.0, le=1.0)
    inspector: str
    inspection_comment: str | None = None

    def urgency(self) -> Urgency:
        r = self.defect_rate
        if r >= 0.20:
            return Urgency.critical
        if r >= 0.10:
            return Urgency.high
        if r >= 0.05:
            return Urgency.medium
        return Urgency.low

    def is_actionable(self) -> bool:
        return not self.resolved and self.defect_rate >= 0.05

    def free_text(self) -> str:
        return " ".join(filter(None, [self.inspection_comment, self.notes]))

    def searchable_text(self) -> str:
        bits = [
            f"quality flag {self.defect_type} on machine {self.machine_id} line {self.line_id}",
            f"batch {self.batch_id} defect rate {self.defect_rate:.3f}",
            f"inspector {self.inspector}",
            self.inspection_comment, self.notes,
        ]
        return " ; ".join(filter(None, bits))


class SparePartUpdate(BaseEvent):
    event_type: Literal[EventType.spare_part_update] = EventType.spare_part_update
    part_id: str
    part_name: str
    warehouse: str
    quantity_delta: int
    quantity_on_hand: int = Field(ge=0)
    machine_id: str | None = None
    reorder_threshold: int = 5
    lead_time_days: int = 7

    @field_validator("quantity_delta")
    @classmethod
    def _delta_nonzero(cls, v: int) -> int:
        if v == 0:
            raise ValueError("quantity_delta must be non-zero")
        return v

    def urgency(self) -> Urgency:
        if self.quantity_on_hand == 0:
            return Urgency.critical
        if self.quantity_on_hand <= self.reorder_threshold:
            return Urgency.high
        return Urgency.low

    def is_actionable(self) -> bool:
        return self.quantity_on_hand <= self.reorder_threshold

    def free_text(self) -> str:
        return " ".join(filter(None, [self.part_name, self.notes]))

    def searchable_text(self) -> str:
        verb = "consumed" if self.quantity_delta < 0 else "restocked"
        bits = [
            f"spare part {self.part_name} ({self.part_id}) {verb} "
            f"{abs(self.quantity_delta)} at {self.warehouse}",
            f"quantity on hand {self.quantity_on_hand} reorder threshold {self.reorder_threshold}",
        ]
        if self.machine_id:
            bits.append(f"for machine {self.machine_id}")
        if self.notes:
            bits.append(self.notes)
        return " ; ".join(bits)


class TechnicianShift(BaseEvent):
    event_type: Literal[EventType.technician_shift] = EventType.technician_shift
    technician_id: str
    name: str
    shift: Literal["morning", "afternoon", "night"]
    zone: str
    status: Literal["clock_in", "clock_out", "break"]
    skills: list[str] = Field(default_factory=list)
    start_time: datetime | None = None
    end_time: datetime | None = None

    @model_validator(mode="after")
    def _check_shift_window(self) -> "TechnicianShift":
        if self.start_time and self.end_time and self.end_time < self.start_time:
            raise ValueError("end_time must not precede start_time")
        return self

    @property
    def available(self) -> bool:
        """A technician is available for dispatch only while clocked in."""
        return self.status == "clock_in"

    def free_text(self) -> str:
        return " ".join(filter(None, [" ".join(self.skills), self.notes]))

    def searchable_text(self) -> str:
        return (
            f"technician {self.name} ({self.technician_id}) {self.status} "
            f"for {self.shift} shift in zone {self.zone} "
            f"skills {', '.join(self.skills)}"
        )


# Discriminated union accepted by the ingestion endpoint.
AnyEvent = Annotated[
    Union[
        MachineAlert,
        MaintenanceRequest,
        QualityFlag,
        SparePartUpdate,
        TechnicianShift,
    ],
    Field(discriminator="event_type"),
]

# Registry: event_type value -> concrete model, for reconstructing stored events.
EVENT_MODELS: dict[str, type[BaseEvent]] = {
    EventType.machine_alert.value: MachineAlert,
    EventType.maintenance_request.value: MaintenanceRequest,
    EventType.quality_flag.value: QualityFlag,
    EventType.spare_part_update.value: SparePartUpdate,
    EventType.technician_shift.value: TechnicianShift,
}


def parse_event(data: dict) -> BaseEvent:
    """Reconstruct a typed event from a stored/raw dict via the registry."""
    etype = data.get("event_type")
    model = EVENT_MODELS.get(etype)
    if model is None:
        raise ValueError(f"unknown event_type: {etype!r}")
    return model.model_validate(data)


# --------------------------------------------------------------------------- #
# Request / response envelopes
# --------------------------------------------------------------------------- #
class BatchIngestRequest(BaseModel):
    events: list[AnyEvent] = Field(min_length=1, max_length=500)


class ExplainRequest(BaseModel):
    recommendation: dict


class QueryRequest(BaseModel):
    q: str = Field(min_length=1, max_length=2000)


class IngestResponse(BaseModel):
    event_id: UUID
    event_type: EventType
    status: Literal["ingested", "partial"]
    stages: dict[str, str]


class BatchIngestResponse(BaseModel):
    accepted: int
    ingested: int
    partial: int
    results: list[IngestResponse]


class StoredEvent(BaseModel):
    event_id: UUID
    event_type: EventType
    machine_id: str | None
    timestamp: datetime
    payload: dict


class CorrelatedEventsResponse(BaseModel):
    correlation_id: UUID
    source: Literal["redis", "postgres"]
    count: int
    events: list[StoredEvent]


# ----- recommendation engine ----- #
class Recommendation(BaseModel):
    rank: int
    event_id: UUID
    event_type: EventType
    machine_id: str | None
    line_id: str | None
    urgency: Urgency
    score: float
    factors: dict[str, float]
    reason: str


class RecommendationResponse(BaseModel):
    generated_at: datetime
    open_event_count: int
    latency_ms: dict[str, float]
    recommendations: list[Recommendation]


# ----- hybrid search ----- #
class SearchResult(BaseModel):
    event_id: UUID
    event_type: EventType
    machine_id: str | None
    semantic_score: float
    bm25_score: float
    fused_score: float
    payload: dict


class HybridSearchResponse(BaseModel):
    query: str
    count: int
    filters: dict
    latency_ms: dict[str, float]
    results: list[SearchResult]


# ----- operational state ----- #
class OperationalStateResponse(BaseModel):
    open_issue_count: int
    technician_count: int
    available_technicians: int
    open_issues: list[dict]
    technicians: list[dict]


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    services: dict[str, str]
