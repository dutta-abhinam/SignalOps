"""Hybrid search over operational history.

Combines two retrieval paths and fuses their scores:

- **BM25** lexical search over event free-text fields pulled from Postgres
  (true Okapi BM25 via ``rank_bm25``, computed over a bounded recent window).
- **Semantic** vector search over Qdrant embeddings.

Fusion::

    fused = 0.6 × semantic_norm + 0.4 × bm25_norm

Both paths run concurrently and each reports its own retrieval latency, so the
bottleneck is visible. Structured filters (machine_id, event_type, time_window,
sla_breach) are pushed into Postgres for BM25 and applied as a Qdrant
filter / post-filter for the semantic path.
"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timedelta, timezone

from rank_bm25 import BM25Okapi

import db
from config import settings
from logging_config import get_logger
from models import HybridSearchResponse, SearchResult

logger = get_logger(__name__)

_SEMANTIC_WEIGHT = 0.6
_BM25_WEIGHT = 0.4
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.IGNORECASE)
_UNIT_MINUTES = {"s": 1 / 60, "m": 1, "h": 60, "d": 1440}


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def parse_time_window(window: str | int | None) -> datetime | None:
    """Parse '48h' / '30m' / '2d' / minutes-int into an absolute `since`."""
    if window is None:
        return None
    if isinstance(window, (int, float)):
        minutes = float(window)
    else:
        m = _WINDOW_RE.match(window)
        if not m:
            raise ValueError(f"invalid time_window: {window!r} (use e.g. '48h', '30m')")
        minutes = int(m.group(1)) * _UNIT_MINUTES[m.group(2).lower()]
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


def _minmax_norm(scores: dict[str, float]) -> dict[str, float]:
    if not scores:
        return {}
    vals = list(scores.values())
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-12:
        return {k: 1.0 for k in scores}  # all equal -> full credit
    return {k: (v - lo) / (hi - lo) for k, v in scores.items()}


def _passes_semantic_filter(
    payload: dict, since: datetime | None, sla_breach: bool, now: datetime
) -> bool:
    """time_window / sla_breach post-filter for semantic hits (BM25 filters in SQL)."""
    ts_raw = payload.get("timestamp")
    ts = None
    if ts_raw:
        try:
            ts = datetime.fromisoformat(str(ts_raw))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
        except ValueError:
            ts = None
    if since and (ts is None or ts < since):
        return False
    if sla_breach:
        sla = payload.get("sla_minutes")
        if payload.get("resolved") or not sla or ts is None:
            return False
        if ts >= now - timedelta(minutes=sla):
            return False
    return True


async def _semantic_path(
    clients: "db.Clients", query: str, machine_id, event_type, since, sla_breach, k: int
) -> tuple[dict[str, float], dict[str, dict], float]:
    t0 = time.perf_counter()
    hits = await db.semantic_search(
        clients, query, limit=max(k * 3, 30),
        machine_id=machine_id, event_type=event_type,
    )
    now = datetime.now(timezone.utc)
    scores: dict[str, float] = {}
    payloads: dict[str, dict] = {}
    for h in hits:
        payload = h["payload"] or {}
        if not _passes_semantic_filter(payload, since, sla_breach, now):
            continue
        scores[h["event_id"]] = h["score"]
        payloads[h["event_id"]] = payload
    return scores, payloads, round((time.perf_counter() - t0) * 1000, 2)


def _bm25_compute(corpus: list[dict], query: str) -> dict[str, float]:
    if not corpus:
        return {}
    tokens = [_tokenize(d["text"] or "") or [""] for d in corpus]
    bm25 = BM25Okapi(tokens)
    raw = bm25.get_scores(_tokenize(query))
    return {corpus[i]["event_id"]: float(raw[i]) for i in range(len(corpus))}


async def _bm25_path(
    clients: "db.Clients", query: str, machine_id, event_type, since, sla_breach
) -> tuple[dict[str, float], dict[str, dict], float]:
    t0 = time.perf_counter()
    corpus = await db.fetch_text_corpus(
        clients, machine_id=machine_id, event_type=event_type,
        since=since, sla_breach=sla_breach, limit=settings.bm25_corpus_limit,
    )
    # BM25 scoring is CPU-bound — keep it off the event loop.
    scores = await asyncio.to_thread(_bm25_compute, corpus, query)
    payloads = {d["event_id"]: d["payload"] for d in corpus}
    # Drop zero-score docs (no lexical overlap) so they don't dilute fusion.
    scores = {eid: s for eid, s in scores.items() if s > 0.0}
    return scores, payloads, round((time.perf_counter() - t0) * 1000, 2)


async def hybrid_search(
    clients: "db.Clients",
    query: str,
    machine_id: str | None = None,
    event_type: str | None = None,
    time_window: str | int | None = None,
    sla_breach: bool = False,
    limit: int = 10,
) -> HybridSearchResponse:
    t0 = time.perf_counter()
    since = parse_time_window(time_window)

    # Run both retrieval paths concurrently.
    (sem_scores, sem_payloads, sem_ms), (bm_scores, bm_payloads, bm_ms) = await asyncio.gather(
        _semantic_path(clients, query, machine_id, event_type, since, sla_breach, limit),
        _bm25_path(clients, query, machine_id, event_type, since, sla_breach),
    )

    t_fuse = time.perf_counter()
    sem_norm = _minmax_norm(sem_scores)
    bm_norm = _minmax_norm(bm_scores)
    payloads = {**bm_payloads, **sem_payloads}

    results: list[SearchResult] = []
    for eid in set(sem_norm) | set(bm_norm):
        s = sem_norm.get(eid, 0.0)
        b = bm_norm.get(eid, 0.0)
        fused = _SEMANTIC_WEIGHT * s + _BM25_WEIGHT * b
        payload = payloads.get(eid, {})
        results.append(SearchResult(
            event_id=eid,
            event_type=payload.get("event_type", "machine_alert"),
            machine_id=payload.get("machine_id"),
            semantic_score=round(s, 4),
            bm25_score=round(b, 4),
            fused_score=round(fused, 4),
            payload=payload,
        ))
    results.sort(key=lambda r: r.fused_score, reverse=True)
    results = results[:limit]
    fuse_ms = round((time.perf_counter() - t_fuse) * 1000, 2)
    total_ms = round((time.perf_counter() - t0) * 1000, 2)

    latency = {
        "semantic_search": sem_ms,
        "bm25_search": bm_ms,
        "fusion": fuse_ms,
        "total": total_ms,
    }
    logger.info(
        "hybrid search complete",
        extra={"stage": "hybrid_search_total", "latency_ms": total_ms,
               "count": len(results), "status": "ok"},
    )
    return HybridSearchResponse(
        query=query,
        count=len(results),
        filters={
            "machine_id": machine_id, "event_type": event_type,
            "time_window": time_window, "sla_breach": sla_breach,
        },
        latency_ms=latency,
        results=results,
    )
