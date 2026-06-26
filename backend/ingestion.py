"""Ingestion endpoints.

The core path receives an event and fans it out to Postgres, Qdrant and Redis
**in parallel** via ``asyncio.gather`` (latency rule: never run calls
sequentially if they can be parallel). Each write logs its own stage latency,
and the whole operation is wrapped in an ``ingest_total`` stage timer. After a
successful write the event is published to the live-update channel.
"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

import agent
import db
import ranking
import search
from logging_config import get_logger, stage_timer
from models import (
    AnyEvent,
    BatchIngestRequest,
    BatchIngestResponse,
    CorrelatedEventsResponse,
    ExplainRequest,
    HybridSearchResponse,
    IngestResponse,
    OperationalStateResponse,
    QueryRequest,
    RecommendationResponse,
    StoredEvent,
)

logger = get_logger(__name__)
router = APIRouter(tags=["ingestion"])

# Names line up positionally with the gather() call below.
_WRITE_STAGES = ("postgres", "qdrant", "redis")


async def _ingest_one(clients: db.Clients, event: AnyEvent) -> IngestResponse:
    """Write a single event to all stores in parallel, then publish it."""
    eid = str(event.event_id)

    async with stage_timer(
        logger, "ingest_total", eid,
        event_type=event.event_type, machine_id=event.machine_id,
    ):
        results = await asyncio.gather(
            db.write_postgres(clients, event),
            db.write_qdrant(clients, event),
            db.write_redis(clients, event),
            return_exceptions=True,
        )

    stages: dict[str, str] = {}
    failed = False
    for name, result in zip(_WRITE_STAGES, results):
        if isinstance(result, Exception):
            failed = True
            stages[name] = f"error: {result}"
            logger.error(
                "ingest stage error",
                extra={"stage": f"{name}_write", "event_id": eid,
                       "status": "error", "event_type": str(event.event_type)},
            )
        else:
            stages[name] = "ok"

    # Only broadcast events that were durably stored.
    if not failed:
        try:
            await db.publish_event(clients, event)
            stages["publish"] = "ok"
        except Exception as exc:  # noqa: BLE001 — publish failure must not fail ingest
            stages["publish"] = f"error: {exc}"
        # Push a fresh ranked feed whenever the operational state changed.
        if _changes_state(event):
            await _publish_recommendations(clients)

    return IngestResponse(
        event_id=event.event_id,
        event_type=event.event_type,
        status="partial" if failed else "ingested",
        stages=stages,
    )


def _changes_state(event: AnyEvent) -> bool:
    """Whether an event alters the operational state the ranker reads."""
    return event.event_type == "technician_shift" or event.is_actionable() or event.resolved


async def _publish_recommendations(clients: db.Clients) -> None:
    try:
        recs = await ranking.generate_recommendations(clients, top_n=5)
        await db.publish_recommendations(clients, recs.model_dump_json())
    except Exception:  # noqa: BLE001 — feed publish must never fail ingest
        logger.exception("recommendation publish failed",
                         extra={"stage": "recommend_publish", "status": "error"})


@router.post("/ingest", response_model=IngestResponse)
async def ingest(event: AnyEvent, request: Request) -> IngestResponse:
    clients: db.Clients = request.app.state.clients
    return await _ingest_one(clients, event)


@router.post("/agent/explain")
async def agent_explain(body: ExplainRequest, request: Request) -> StreamingResponse:
    """Stream a grounded, cited explanation for a ranked recommendation (SSE)."""
    clients: db.Clients = request.app.state.clients
    rec = body.recommendation
    eid = str(rec.get("event_id"))
    event = await db.get_event_by_id(clients, eid) or rec
    chain: list[dict] = []
    corr = event.get("correlation_id")
    if corr:
        _, chain = await db.get_correlated_events(clients, str(corr))

    async def gen():
        async for ev in agent.explain_recommendation(clients, rec, event, chain):
            yield f"data: {json.dumps(ev, default=str)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.post("/agent/query")
async def agent_query(body: QueryRequest, request: Request) -> StreamingResponse:
    """Stream a grounded, cited answer to a free-form supervisor query (SSE)."""
    clients: db.Clients = request.app.state.clients

    async def gen():
        async for ev in agent.answer_query(clients, body.q):
            yield f"data: {json.dumps(ev, default=str)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.post("/ingest/batch", response_model=BatchIngestResponse)
async def ingest_batch(body: BatchIngestRequest, request: Request) -> BatchIngestResponse:
    clients: db.Clients = request.app.state.clients
    eids = [str(e.event_id) for e in body.events]

    async with stage_timer(logger, "ingest_batch_total", count=len(body.events)):
        results = await asyncio.gather(
            *(_ingest_one(clients, e) for e in body.events)
        )

    ingested = sum(1 for r in results if r.status == "ingested")
    return BatchIngestResponse(
        accepted=len(results),
        ingested=ingested,
        partial=len(results) - ingested,
        results=results,
    )


@router.get("/events/recent", response_model=list[StoredEvent])
async def recent_events(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
) -> list[StoredEvent]:
    clients: db.Clients = request.app.state.clients
    events = await db.get_recent_events(clients, limit=limit)
    return [_to_stored(e) for e in events]


@router.get(
    "/events/correlated/{correlation_id}",
    response_model=CorrelatedEventsResponse,
)
async def correlated_events(
    correlation_id: str, request: Request
) -> CorrelatedEventsResponse:
    clients: db.Clients = request.app.state.clients
    source, events = await db.get_correlated_events(clients, correlation_id)
    if not events:
        raise HTTPException(status_code=404, detail="no events for correlation_id")
    return CorrelatedEventsResponse(
        correlation_id=correlation_id,
        source=source,
        count=len(events),
        events=[_to_stored(e) for e in events],
    )


@router.get("/recommendations", response_model=RecommendationResponse)
async def recommendations(
    request: Request,
    top_n: int = Query(5, ge=1, le=20),
) -> RecommendationResponse:
    """Top ranked actions a supervisor should take right now."""
    clients: db.Clients = request.app.state.clients
    return await ranking.generate_recommendations(clients, top_n=top_n)


@router.get("/state", response_model=OperationalStateResponse)
async def operational_state(
    request: Request,
    limit: int = Query(100, ge=1, le=500),
) -> OperationalStateResponse:
    """Current rolling operational state: open issues + technician availability.

    Reports the true open-issue count (ZCARD) but returns only the top-`limit`
    highest-priority issues for display.
    """
    clients: db.Clients = request.app.state.clients
    total, open_issues, techs = await asyncio.gather(
        db.get_open_event_count(clients),
        db.get_open_events(clients, limit=limit),
        db.get_technicians(clients, use_cache=False),
    )
    available = sum(1 for t in techs if t.get("status") == "clock_in")
    return OperationalStateResponse(
        open_issue_count=total,
        technician_count=len(techs),
        available_technicians=available,
        open_issues=open_issues,
        technicians=techs,
    )


@router.get("/search", response_model=HybridSearchResponse)
async def hybrid_search(
    request: Request,
    q: str = Query(..., min_length=1),
    machine_id: str | None = Query(None),
    event_type: str | None = Query(None),
    time_window: str | None = Query(None, description="e.g. '48h', '30m', '2d'"),
    sla_breach: bool = Query(False),
    limit: int = Query(10, ge=1, le=50),
) -> HybridSearchResponse:
    """Hybrid (BM25 + semantic) retrieval over operational history."""
    clients: db.Clients = request.app.state.clients
    try:
        return await search.hybrid_search(
            clients, query=q, machine_id=machine_id, event_type=event_type,
            time_window=time_window, sla_breach=sla_breach, limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


def _to_stored(e: dict) -> StoredEvent:
    return StoredEvent(
        event_id=e["event_id"],
        event_type=e["event_type"],
        machine_id=e.get("machine_id"),
        timestamp=e["timestamp"],
        payload=e,
    )
