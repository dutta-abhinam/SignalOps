"""Data-store clients and access helpers (Postgres, Qdrant, Redis).

Connection objects live on ``app.state.clients`` and are created/torn down by the
FastAPI lifespan in ``main.py``. Every read/write helper logs its stage latency.

Latency rules enforced here:
- All Postgres and Qdrant calls are async.
- Redis is checked before any Qdrant/Postgres *read* (see ``get_recent_events``).
- The recommendation engine reads its entire input (open issues + technician
  availability) from Redis only — no Postgres/Qdrant on the hot path.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import asyncpg
from qdrant_client import AsyncQdrantClient, models as qmodels
from redis.asyncio import Redis

from config import settings
from logging_config import get_logger, stage_timer

logger = get_logger(__name__)


# --------------------------------------------------------------------------- #
# Embeddings
# --------------------------------------------------------------------------- #
# Real local embeddings via fastembed (BAAI/bge-small-en-v1.5, 384-dim, ONNX on
# CPU). Chosen for latency: it runs in-process with no network egress (the same
# co-location argument that picked Qdrant — see docs/ARCHITECTURE.md). The model
# is baked into the image at build time, so cold-start needs no download.
#
# fastembed's model is synchronous and CPU-bound; callers wrap `embed` in
# `asyncio.to_thread` so it never blocks the event loop.
_embed_model = None


def _get_embed_model():
    global _embed_model
    if _embed_model is None:
        from fastembed import TextEmbedding  # heavy import; load lazily
        _embed_model = TextEmbedding(model_name=settings.embed_model)
    return _embed_model


def embed(text: str) -> list[float]:
    model = _get_embed_model()
    return next(iter(model.embed([text]))).tolist()


def warmup_embeddings() -> None:
    """Load + JIT the embedding model so the first request isn't slow."""
    embed("warmup")


# --------------------------------------------------------------------------- #
# Client container + lifecycle
# --------------------------------------------------------------------------- #
@dataclass
class Clients:
    pg_pool: asyncpg.Pool
    redis: Redis
    qdrant: AsyncQdrantClient


async def init_clients() -> Clients:
    pg_pool = await asyncpg.create_pool(
        dsn=settings.database_url, min_size=2, max_size=10
    )
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    qdrant = AsyncQdrantClient(url=settings.qdrant_url)
    clients = Clients(pg_pool=pg_pool, redis=redis, qdrant=qdrant)
    await ensure_schema(clients)
    await asyncio.to_thread(warmup_embeddings)  # load the model before serving
    logger.info("clients initialised", extra={"stage": "startup", "status": "ok"})
    return clients


async def close_clients(clients: Clients) -> None:
    await clients.pg_pool.close()
    await clients.redis.aclose()
    await clients.qdrant.close()
    logger.info("clients closed", extra={"stage": "shutdown", "status": "ok"})


async def ensure_schema(clients: Clients) -> None:
    async with stage_timer(logger, "ensure_postgres_schema"):
        async with clients.pg_pool.acquire() as conn:
            # Serialize DDL across concurrent workers — `CREATE TABLE IF NOT EXISTS`
            # is not atomic against the type catalog, so parallel workers can hit
            # a duplicate-key error on first boot. A transaction-scoped advisory
            # lock makes only one worker create the schema; the rest no-op.
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(912737)")
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS events (
                    event_id       UUID PRIMARY KEY,
                    event_type     TEXT NOT NULL,
                    machine_id     TEXT,
                    correlation_id UUID,
                    timestamp      TIMESTAMPTZ NOT NULL,
                    payload        JSONB NOT NULL,
                    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                -- Structured-filter columns (added idempotently for existing volumes).
                ALTER TABLE events ADD COLUMN IF NOT EXISTS line_id     TEXT;
                ALTER TABLE events ADD COLUMN IF NOT EXISTS urgency     TEXT;
                ALTER TABLE events ADD COLUMN IF NOT EXISTS resolved    BOOLEAN NOT NULL DEFAULT false;
                ALTER TABLE events ADD COLUMN IF NOT EXISTS sla_minutes INTEGER;
                ALTER TABLE events ADD COLUMN IF NOT EXISTS text        TEXT;
                CREATE INDEX IF NOT EXISTS idx_events_type ON events (event_type);
                CREATE INDEX IF NOT EXISTS idx_events_machine ON events (machine_id);
                CREATE INDEX IF NOT EXISTS idx_events_line ON events (line_id);
                CREATE INDEX IF NOT EXISTS idx_events_ts ON events (timestamp DESC);
                CREATE INDEX IF NOT EXISTS idx_events_resolved ON events (resolved);
                """
            )

    async with stage_timer(logger, "ensure_qdrant_collection"):
        existing = await clients.qdrant.get_collections()
        names = {c.name for c in existing.collections}
        if settings.qdrant_collection not in names:
            try:
                await clients.qdrant.create_collection(
                    collection_name=settings.qdrant_collection,
                    vectors_config=qmodels.VectorParams(
                        size=settings.vector_size,
                        distance=qmodels.Distance.COSINE,
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                # Another worker created it concurrently (409) — benign.
                if "already exists" not in str(exc):
                    raise


# --------------------------------------------------------------------------- #
# Writes
# --------------------------------------------------------------------------- #
async def write_postgres(clients: Clients, event: Any) -> None:
    eid = str(event.event_id)
    async with stage_timer(logger, "postgres_write", eid, event_type=event.event_type):
        async with clients.pg_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO events
                    (event_id, event_type, machine_id, correlation_id, timestamp,
                     line_id, urgency, resolved, sla_minutes, text, payload)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                ON CONFLICT (event_id) DO NOTHING
                """,
                event.event_id,
                event.event_type.value,
                event.machine_id,
                event.correlation_id,
                event.timestamp,
                event.line_id,
                event.urgency().value,
                event.resolved,
                event.sla_minutes,
                event.free_text(),
                json.dumps(event.model_dump(mode="json")),
            )


async def write_qdrant(clients: Clients, event: Any) -> None:
    eid = str(event.event_id)
    async with stage_timer(logger, "qdrant_write", eid, event_type=event.event_type):
        vector = await asyncio.to_thread(embed, event.searchable_text())
        await clients.qdrant.upsert(
            collection_name=settings.qdrant_collection,
            points=[
                qmodels.PointStruct(
                    id=eid,
                    vector=vector,
                    payload=event.model_dump(mode="json"),
                )
            ],
        )


def _open_subject(event: Any) -> str | None:
    """Stable key for the subject an open issue is tracked against."""
    if event.machine_id:
        return f"machine:{event.machine_id}"
    part_id = getattr(event, "part_id", None)
    return f"part:{part_id}" if part_id else None


async def write_redis(clients: Clients, event: Any) -> None:
    eid = str(event.event_id)
    blob = json.dumps(event.model_dump(mode="json"))
    async with stage_timer(logger, "redis_write", eid, event_type=event.event_type):
        pipe = clients.redis.pipeline()
        # Rolling list of the most recent events.
        pipe.lpush(settings.recent_events_key, blob)
        pipe.ltrim(settings.recent_events_key, 0, settings.recent_events_max - 1)
        # Latest-state caches keyed by machine and by type.
        if event.machine_id:
            pipe.set(f"machine:{event.machine_id}:last", blob,
                     ex=settings.cache_ttl_seconds)
        pipe.set(f"type:{event.event_type}:last", blob, ex=settings.cache_ttl_seconds)
        # Correlation-chain index.
        if event.correlation_id:
            ckey = f"{settings.correlation_key_prefix}:{event.correlation_id}"
            pipe.rpush(ckey, blob)
            pipe.expire(ckey, settings.correlation_ttl_seconds)

        # --- rolling operational state (recommendation-engine input) --- #
        if event.event_type == "technician_shift":
            pipe.hset(settings.technicians_key, event.technician_id, blob)
            invalidate_technician_cache()  # availability changed
        else:
            subject = _open_subject(event)
            if subject:
                okey = f"{settings.open_issue_prefix}:{subject}"
                if event.is_actionable():
                    # Score the open issue by its static base priority so the
                    # ranking hot path can pull just the top candidates.
                    import ranking  # local import avoids any import-order coupling
                    priority = ranking.base_priority(event.model_dump(mode="json"))
                    pipe.set(okey, blob, ex=settings.open_issue_ttl_seconds)
                    pipe.zadd(settings.open_zset_key, {okey: priority})
                elif event.resolved:
                    pipe.delete(okey)
                    pipe.zrem(settings.open_zset_key, okey)
        await pipe.execute()


async def publish_event(clients: Clients, event: Any) -> None:
    """Fan an event out to the live-update pub/sub channel (WebSocket source)."""
    eid = str(event.event_id)
    blob = json.dumps(event.model_dump(mode="json"))
    async with stage_timer(logger, "redis_publish", eid, event_type=event.event_type):
        await clients.redis.publish(settings.events_channel, blob)


async def publish_recommendations(clients: Clients, payload: str) -> None:
    """Push a fresh ranked recommendation set to the live recommendation feed."""
    await clients.redis.publish(settings.recommendations_channel, payload)


async def get_event_by_id(clients: Clients, event_id: str) -> dict | None:
    """Fetch a single stored event's payload by id (Postgres)."""
    async with stage_timer(logger, "postgres_get_event", event_id):
        async with clients.pg_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT payload FROM events WHERE event_id = $1", UUID(event_id)
            )
    return json.loads(row["payload"]) if row else None


# --------------------------------------------------------------------------- #
# Operational state reads (Redis-only, hot path for the recommendation engine)
# --------------------------------------------------------------------------- #
async def get_open_event_count(clients: Clients) -> int:
    return int(await clients.redis.zcard(settings.open_zset_key))


async def get_open_events(clients: Clients, limit: int | None = None) -> list[dict]:
    """Return the highest-priority open issues from Redis (top-`limit`).

    Reads from the scored sorted set so only the top candidates are fetched —
    O(log N + K) rather than scanning every open issue. Expired blobs are pruned
    from the set on read (TTL acts as a soft auto-resolve).
    """
    redis = clients.redis
    stop = -1 if limit is None else max(0, limit - 1)
    keys = await redis.zrevrange(settings.open_zset_key, 0, stop)
    if not keys:
        return []
    blobs = await redis.mget(keys)
    events: list[dict] = []
    stale: list[str] = []
    for key, blob in zip(keys, blobs):
        if blob is None:  # blob TTL expired -> drop the now-dead set member
            stale.append(key)
        else:
            events.append(json.loads(blob))
    if stale:
        await redis.zrem(settings.open_zset_key, *stale)
    return events


# Per-process technician availability cache. Availability changes rarely (only on
# shift events), so a short TTL removes one Redis round-trip + parse from most
# ranking calls. Each uvicorn worker keeps its own copy; staleness is bounded by
# technician_cache_ttl_seconds.
_tech_cache: dict[str, Any] = {"ts": 0.0, "data": None}


def invalidate_technician_cache() -> None:
    _tech_cache["data"] = None


async def get_technicians(clients: Clients, use_cache: bool = True) -> list[dict]:
    if (
        use_cache
        and _tech_cache["data"] is not None
        and (time.monotonic() - _tech_cache["ts"]) < settings.technician_cache_ttl_seconds
    ):
        return _tech_cache["data"]
    raw = await clients.redis.hgetall(settings.technicians_key)
    data = [json.loads(v) for v in raw.values()]
    _tech_cache["data"] = data
    _tech_cache["ts"] = time.monotonic()
    return data


async def get_operational_state(
    clients: Clients, limit: int | None = None
) -> tuple[list[dict], list[dict], int]:
    """Fetch (top-`limit` open_issues, technicians, total_open_count) from Redis.

    The ranking hot path passes ``limit=candidate_window`` so it only ever pulls
    the top candidates, keeping latency flat regardless of total open-issue count.
    The total count (ZCARD, O(1)) is returned so callers can still report scale.
    """
    limit = settings.candidate_window if limit is None else limit
    async with stage_timer(logger, "redis_fetch_state"):
        open_events, techs, total = await asyncio.gather(
            get_open_events(clients, limit=limit),
            get_technicians(clients),
            get_open_event_count(clients),
        )
    return open_events, techs, total


# --------------------------------------------------------------------------- #
# Generic reads (cache-first)
# --------------------------------------------------------------------------- #
async def get_recent_events(clients: Clients, limit: int = 50) -> list[dict]:
    """Return recent events, checking Redis before falling back to Postgres."""
    async with stage_timer(logger, "redis_read_recent", count=limit):
        cached = await clients.redis.lrange(settings.recent_events_key, 0, limit - 1)
    if cached:
        return [json.loads(c) for c in cached]

    async with stage_timer(logger, "postgres_read_recent", count=limit):
        async with clients.pg_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT payload FROM events ORDER BY timestamp DESC LIMIT $1", limit
            )
    return [json.loads(r["payload"]) for r in rows]


async def get_correlated_events(
    clients: Clients, correlation_id: str
) -> tuple[str, list[dict]]:
    """Return all events sharing a correlation_id, Redis-first then Postgres."""
    ckey = f"{settings.correlation_key_prefix}:{correlation_id}"
    async with stage_timer(logger, "redis_read_correlation", correlation_id):
        cached = await clients.redis.lrange(ckey, 0, -1)
    if cached:
        return "redis", [json.loads(c) for c in cached]

    async with stage_timer(logger, "postgres_read_correlation", correlation_id):
        async with clients.pg_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT payload FROM events
                WHERE correlation_id = $1
                ORDER BY timestamp ASC
                """,
                UUID(correlation_id),
            )
    return "postgres", [json.loads(r["payload"]) for r in rows]


# --------------------------------------------------------------------------- #
# Search primitives (used by search.py)
# --------------------------------------------------------------------------- #
def build_filter_sql(
    machine_id: str | None,
    event_type: str | None,
    since: datetime | None,
    sla_breach: bool,
    start_index: int = 1,
) -> tuple[str, list]:
    """Build a parameterised WHERE clause from structured filters."""
    clauses: list[str] = []
    params: list = []
    i = start_index

    if machine_id:
        clauses.append(f"machine_id = ${i}")
        params.append(machine_id.upper())
        i += 1
    if event_type:
        clauses.append(f"event_type = ${i}")
        params.append(event_type)
        i += 1
    if since:
        clauses.append(f"timestamp >= ${i}")
        params.append(since)
        i += 1
    if sla_breach:
        # Open issue whose age exceeds its SLA window.
        clauses.append(
            "resolved = false AND sla_minutes IS NOT NULL "
            "AND timestamp < now() - (sla_minutes * interval '1 minute')"
        )

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


async def fetch_text_corpus(
    clients: Clients,
    machine_id: str | None = None,
    event_type: str | None = None,
    since: datetime | None = None,
    sla_breach: bool = False,
    limit: int | None = None,
) -> list[dict]:
    """Fetch candidate rows (id + text + payload) from Postgres for BM25."""
    limit = limit or settings.bm25_corpus_limit
    where, params = build_filter_sql(machine_id, event_type, since, sla_breach)
    sql = (
        f"SELECT event_id, event_type, machine_id, text, payload "
        f"FROM events {where} ORDER BY timestamp DESC LIMIT ${len(params) + 1}"
    )
    params.append(limit)
    async with stage_timer(logger, "postgres_bm25_fetch", count=limit):
        async with clients.pg_pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
    return [
        {
            "event_id": str(r["event_id"]),
            "event_type": r["event_type"],
            "machine_id": r["machine_id"],
            "text": r["text"] or "",
            "payload": json.loads(r["payload"]),
        }
        for r in rows
    ]


def _qdrant_filter(machine_id: str | None, event_type: str | None):
    must = []
    if machine_id:
        must.append(qmodels.FieldCondition(
            key="machine_id", match=qmodels.MatchValue(value=machine_id.upper())))
    if event_type:
        must.append(qmodels.FieldCondition(
            key="event_type", match=qmodels.MatchValue(value=event_type)))
    return qmodels.Filter(must=must) if must else None


async def semantic_search(
    clients: Clients,
    query: str,
    limit: int = 20,
    machine_id: str | None = None,
    event_type: str | None = None,
) -> list[dict]:
    """Qdrant vector search returning [{event_id, score, payload}]."""
    qfilter = _qdrant_filter(machine_id, event_type)
    vector = await asyncio.to_thread(embed, query)
    async with stage_timer(logger, "qdrant_semantic_search", count=limit):
        hits = await clients.qdrant.query_points(
            collection_name=settings.qdrant_collection,
            query=vector,
            limit=limit,
            query_filter=qfilter,
            with_payload=True,
        )
    return [
        {"event_id": str(h.id), "score": float(h.score), "payload": h.payload}
        for h in hits.points
    ]


# Back-compat thin wrapper used by the older /search endpoint.
async def search_events(clients: Clients, query: str, limit: int = 10) -> list[dict]:
    hits = await semantic_search(clients, query, limit=limit)
    return [{"score": h["score"], "payload": h["payload"]} for h in hits]


# --------------------------------------------------------------------------- #
# Health
# --------------------------------------------------------------------------- #
async def _ping_postgres(clients: Clients) -> None:
    async with clients.pg_pool.acquire() as conn:
        await conn.fetchval("SELECT 1")


async def _ping_redis(clients: Clients) -> None:
    await clients.redis.ping()


async def _ping_qdrant(clients: Clients) -> None:
    await clients.qdrant.get_collections()


async def ping_all(clients: Clients) -> dict[str, str]:
    """Probe all three stores concurrently and report per-store status."""
    names = ("postgres", "redis", "qdrant")
    results = await asyncio.gather(
        _ping_postgres(clients),
        _ping_redis(clients),
        _ping_qdrant(clients),
        return_exceptions=True,
    )
    return {
        name: "ok" if not isinstance(r, Exception) else f"error: {r}"
        for name, r in zip(names, results)
    }
