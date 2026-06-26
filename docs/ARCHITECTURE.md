# Nexusolve — Architecture & Design Decisions

This document explains *why* the system is built the way it is, with the
measured numbers behind each decision. All latency figures are real, taken from
`tests/benchmark.py`, `tests/scaletest.py`, `tests/load_test.py`, and
`tests/capacity_probe.py` on this stack.

> **Measurement caveat used throughout:** on Windows, Docker Desktop routes
> `localhost` through a WSL2 port-proxy that adds ~80–240ms of wall-clock
> latency and caps throughput. Every number is reported twice where it matters —
> **server-measured** (the `latency_ms` the endpoints emit, taken inside the
> container) and **in-network** (container→container, bypassing the proxy). The
> server/in-network numbers reflect what a Linux host or hosted deployment sees.

---

## 1. System overview

```
            ┌─────────────┐   POST /ingest        ┌──────────────────────┐
 generator ─┤ event stream├──────────────────────▶│  FastAPI (4 workers) │
            └─────────────┘                        │  async everywhere    │
                                                   └───────┬──────────────┘
                         parallel writes (asyncio.gather)  │
                ┌───────────────────┬─────────────────────┼───────────────┐
                ▼                   ▼                     ▼                ▼
          ┌──────────┐       ┌──────────┐          ┌──────────┐    Redis pub/sub
          │ Postgres │       │  Qdrant  │          │  Redis   │  ── events:stream
          │ (history │       │ (vector  │          │ (rolling │  ── recommendations:stream
          │ +filters)│       │  search) │          │  state)  │
          └────┬─────┘       └────┬─────┘          └────┬─────┘
               │ BM25 corpus       │ semantic            │ open issues (ZSET) +
               └──────┬────────────┘                     │ technicians (hash)
                      ▼                                   ▼
                 hybrid search                    recommendation engine
                      │                                   │
                      └──────────────┬────────────────────┘
                                     ▼
                          LLM agent (Haiku, streaming, cited)
                                     │
                                     ▼
                       React dashboard ◀── WebSocket (events + recommendations)
```

Data stores are split by access pattern:
- **Postgres** — durable history + structured filtering (machine, type, line,
  SLA, time window). Source of truth.
- **Qdrant** — semantic vector search over event free-text.
- **Redis** — rolling operational state and pub/sub. The recommendation hot path
  reads *only* Redis.

---

## 2. Event schema design

Five event types share a `BaseEvent` and are accepted at `/ingest` as a
Pydantic **discriminated union** keyed on `event_type` (see `backend/models.py`).
Field choices were driven by what the downstream features need:

| Field | Type(s) it's on | Why it exists |
|---|---|---|
| `event_id`, `timestamp` | all | Identity + recency. Citations reference `event_id`. |
| `correlation_id` | all | Ties a burst/chain into one incident — the ranker gives correlated events higher impact, and `/events/correlated/{id}` reconstructs the chain. |
| `machine_id`, `line_id` | all | Structured filtering and "Line 2" style queries. Normalised (trimmed/upper-cased) on input. |
| `notes` + type-specific free text (`message`, `description`, `inspection_comment`) | all | The **semantic / BM25 search targets**. The assignment explicitly wants search over technician notes / inspection comments. |
| `resolved`, `sla_minutes` | all | Enables the "unresolved within SLA" query (`sla_breach` filter) and soft auto-resolve. |
| `severity` / `priority` / `defect_rate` / `quantity_on_hand` | per type | Each type expresses urgency differently; these map to a **unified `urgency()`** so the ranker compares apples to apples. |
| `required_skill` | alert, maintenance | Drives technician skill-fit matching. |
| `skills`, `status` (→ `available`) | technician_shift | Lets the ranker reason about who can actually be dispatched. |

**Why a unified `urgency()` instead of raw fields:** the recommendation engine
must rank a `quality_flag` against a `machine_alert` against a
`spare_part_update`. Each type computes urgency from its own native signal
(severity, priority, defect rate, stock level) but projects onto one
`low/medium/high/critical` scale, so a single weight table applies to all of
them.

**Why store both a JSONB `payload` and structured columns:** the full event is
kept as JSONB for fidelity and replay; `machine_id`, `event_type`, `line_id`,
`urgency`, `resolved`, `sla_minutes`, and a flattened `text` column are
duplicated as indexed columns so structured filters and the BM25 corpus fetch
are index-backed, not JSONB scans.

---

## 3. Ranking formula

The engine (`backend/ranking.py`) scores every open issue and returns the top-N:

```
score = urgency_weight × impact_score × technician_fit × recency_bonus
```

A **multiplicative** form was chosen so that a weakness in any dimension pulls
the score down (an urgent job with no available technician shouldn't outrank an
equally urgent, actionable one), while no single dimension can dominate the
others to absurdity.

### Exact weights

**`urgency_weight`** — level → weight:

| low | medium | high | critical |
|---|---|---|---|
| 1.0 | 2.5 | 4.0 | 6.0 |

Non-linear on purpose: a critical issue is worth ~6 low issues, reflecting the
real cost asymmetry of a plant stoppage vs. routine variation.

**`impact_score`** (downstream blast radius) — type base + modifiers:

| base: machine_alert | quality_flag | maintenance_request | spare_part_update |
|---|---|---|---|
| 1.5 | 1.3 | 1.2 | 1.0 |

- `+0.5` if the event has a `correlation_id` (part of an incident chain → larger impact; see SOP-006).
- `+0.3` if a critical machine alert.
- `+ min(0.5, defect_rate × 2)` for quality flags (a 25% defect rate adds the full 0.5).
- `+0.4` for a spare part at `quantity_on_hand == 0` (stockout blocks any dependent repair).

**`technician_fit`** ∈ {1.0, 0.6, 0.4} — captures skill fit, availability, and
contention:

| 1.0 | 0.6 | 0.4 |
|---|---|---|
| matching skilled technician is available (or job needs no technician) | a skilled technician exists but is **already committed** this cycle (contention) | no available technician has the skill — escalate |

Contention is resolved by a greedy pass: jobs are sorted by provisional priority,
and each claims a matching available technician; the second of two urgent jobs
competing for the same scarce skill drops to 0.6 and its reasoning says so. This
is exactly the "conflicting priorities" scenario the brief asks for (and SOP-005
codifies).

**`recency_bonus`** = `max(0.1, exp(−age_minutes / 30))` — an exponential decay
with a 30-minute half-life, floored at 0.1. Open-issue TTL is also ~30 min, so
within the live window recency stays ≥ ~0.37 and urgency dominates ordering;
recency only breaks ties among similar-urgency items.

### Justification of the approach
Multi-signal, explainable, and cheap: every term is a bounded arithmetic
function of fields already in the event, so the whole score is computable in
microseconds with a human-readable factor breakdown attached to each
recommendation (`factors` + `reason`), which is what the LLM agent then explains
and the dashboard renders.

---

## 4. Vector DB: Qdrant over Pinecone

The decision criterion for this assignment is **latency**, and the dominant
latency term for a vector lookup in a latency-first system is *where the index
lives relative to the app*.

- **Co-location, not egress.** Pinecone is a managed SaaS: every query is an
  HTTPS round-trip out of your cluster to Pinecone's region and back — typically
  tens of milliseconds of network alone, before any search work, plus a hard
  dependency on the public internet. Qdrant is open-source and runs as a
  container **in the same Docker network / cluster** as the backend, so a query
  is an intra-cluster call. On this stack the semantic path measures
  **~5–15ms server-side** end-to-end (`tests/benchmark.py`), with no egress and
  no third-party availability in the critical path.
- **Self-hosted scale fits the workload.** A plant's event history is
  thousands–millions of vectors, comfortably served by a single Qdrant node
  (Rust + HNSW). We don't need Pinecone's managed horizontal scale, and paying
  for it would mean accepting the network hop it implies.
- **Cost-at-latency and reproducibility.** Qdrant is free to run and ships in the
  same `docker compose up` as everything else, so the evaluator's cold-start is
  one command with no API keys or accounts. The latency profile on the
  evaluator's machine is the same as in production.
- **Tradeoff acknowledged.** Pinecone removes ops burden (no node to manage,
  automatic scaling/replication). For a latency-graded, self-contained system
  that ops simplicity isn't worth the per-query network round-trip, so Qdrant
  wins here. At true multi-region, multi-tenant SaaS scale the calculus could
  flip.

> Embeddings use **fastembed** (`BAAI/bge-small-en-v1.5`, 384-dim, ONNX on CPU),
> running in-process with no network egress — the same co-location argument that
> picked Qdrant. The model is baked into the backend image at build time, so
> cold-start needs no download. Measured: semantic scores are well-graded
> (e.g. 1.0 / 0.95 / 0.85 for a relevant query vs. ~0.10 noise from the earlier
> hash placeholder), and the real encode adds only single-digit ms to the search
> path (hybrid search server p50 ~10ms). The recommendation hot path doesn't
> embed, so it is unaffected.

---

## 5. WebSocket over polling (dashboard)

The dashboard must feel live: the ranked recommendation feed changes on **every
state-changing event**, which arrive every 0.5–3s (and in bursts). Two options:

- **Polling** at that freshness means hitting `/recommendations` every ~0.5–1s
  per client regardless of whether anything changed — mostly wasted requests,
  and still up to a full interval stale. To not miss a burst you'd have to poll
  even faster, multiplying the waste.
- **WebSocket (chosen).** The backend publishes a fresh ranked set to a Redis
  pub/sub channel **only when state changes**, and `/ws/recommendations` fans it
  out to every connected client across all 4 workers. Clients get sub-second
  updates with **zero polling overhead**, and the server controls cadence (it can
  debounce). A separate `/ws/events` streams the raw timeline the same way.

This directly serves the latency goal: updates are push-based and bounded by the
ingest→publish path (single-digit ms server-side), not by a poll interval. SSE
was a close alternative but WebSocket gives a single bidirectional channel and is
trivial to fan out from Redis pub/sub. On connect, `/ws/recommendations` sends an
immediate snapshot so a fresh client isn't blank until the next change.

The LLM agent endpoints (`/agent/explain`, `/agent/query`) use **SSE** rather
than WebSocket, because they're request-scoped token streams (one request → one
streamed answer), which is exactly SSE's shape.

---

## 6. Latency optimisations — before/after

All server-measured unless noted. Sources: `tests/benchmark.py`,
`tests/scaletest.py`.

### 6.1 Parallel writes on ingest (`asyncio.gather`)
`/ingest` writes Postgres + Qdrant + Redis concurrently rather than
sequentially. Per-stage vs. total for one event:

| postgres_write | qdrant_write | redis_write | **ingest_total** |
|---|---|---|---|
| 3.49ms | 9.87ms | 1.05ms | **10.14ms** |

`ingest_total` ≈ the **slowest leg (9.87ms)**, not the sum (14.4ms) — proof the
three writes genuinely overlap. Sequential would be ~42% slower per event.

### 6.2 Recommendation hot path — Redis-only + parallel reads
The engine's only I/O is one `asyncio.gather` of the open-issue set + technician
hash from Redis; it never touches Postgres or Qdrant. A short-TTL (2s)
in-process technician cache removes one Redis round-trip per call. Result:
**server p50 ~1.1ms, p95 ~1.45ms** sequentially.

### 6.3 Recommendation scaling — the headline optimisation
Latency vs. number of open issues, three implementations:

| Open issues | v0: Pydantic-per-event O(N) | v1: raw-dict scoring O(N) | **v2: sorted-set top-K O(K)** |
|---:|---:|---:|---:|
| ~500 | 12.6ms | 6.8ms | **1.2ms** |
| ~1,000 | 24.0ms | 12.2ms | **1.1ms** |
| ~2,000 | 48.1ms | 23.3ms | **1.2ms** |
| ~3,000 | 71.8ms | 34.8ms | **1.3ms** |
| ~6,000 | — | — | **1.8ms** |

- **v0→v1:** stop re-validating a Pydantic model per open event (events are
  validated once at ingest); score directly off the Redis dicts and build models
  only for the final top-N → ~5× faster scoring.
- **v1→v2:** store open issues in a Redis **sorted set scored by static base
  priority** (`urgency × impact`, computed at ingest); the hot path `ZREVRANGE`s
  only the top `candidate_window` (50) candidates and fully re-scores those with
  live recency + fit → **flat ~1–2ms regardless of scale** (O(log N + K)).
  Tradeoff: re-ranks only the top-50 by static priority; within the 30-min TTL
  window recency stays ≥ ~0.37 so urgency dominates and the true top-5 are
  reliably inside the top-50. `candidate_window` tunes the safety margin.

v0 breaks the 100ms target at p95 around ~2,500 open issues; **v2 has no such
ceiling** in tested range.

### 6.4 LLM explanation cache
Identical `event_state` (hash of recommendation + event) returns the cached
explanation from Redis — **~0.32ms, zero tokens** — versus a live Haiku
generation. Plus prompt caching (`cache_control: ephemeral`) on the system
prompt + SOP corpus to cut time-to-first-token on cache-cold calls.

### 6.5 Concurrency — multiple workers
Under 25-way concurrent load, a single uvicorn worker showed a wall p95 ~360ms
(head-of-line queueing) while the **handler itself stayed ~3ms**. Running 4
workers (`WEB_CONCURRENCY=4`, safe because all state is in
Redis/Postgres/Qdrant) removes the serialization; throughput rose to ~440 req/s
in-network.

---

## 7. Load test results & where the system degrades

3-phase test (`tests/load_test.py`): ramp 1→50/s (60s), hold 50/s (30s), burst
200/s (10s). **0% error rate in every phase and every run** — under overload,
requests queue behind an in-flight cap rather than failing.

| Phase (offered) | Ingestion p95 (in-network) | Ingestion p95 (host, Win proxy) |
|---|---|---|
| RAMP 1→50/s | 32ms | 105ms |
| HOLD 50/s | 37ms | 136ms |
| BURST 200/s | **50ms** | 12,445ms (proxy saturated) |

- **Recommendation latency stayed flat throughout: server p95 ~6.7ms**, even
  while ingestion ran at 200/s — the ranker is never the bottleneck.
- **Throughput:** in-network processed the full 196/s at 200 offered; the host
  path topped out ~80–146/s purely due to the Windows port-proxy.

### Where it degrades (`tests/capacity_probe.py`, in-network)

| Offered | Processed | p50 | p95 |
|---:|---:|---:|---:|
| 100/s | 96/s | 16ms | 30ms |
| 200/s | 193/s | 20ms | 44ms |
| **400/s** | 289/s | 38ms | **1,915ms** ← crosses 500ms |
| 800/s | 397/s | 2,918ms | 9,069ms |
| 1,800/s | 720/s | 16,205ms | 29,367ms |

**Ingestion p95 first crosses 500ms at ~400 events/sec offered.** Below that,
through 200/s, the system is comfortable (p95 ≤ 44ms, 0 errors). The knee is
sharp: 200/s healthy, 400/s saturated.

**Diagnosed bottleneck at the knee:** every *actionable* ingest triggers a full
`generate_recommendations` + publish on top of its 3 parallel writes. At ~400/s
of mostly-actionable events that's ~400 recompute+publish operations/sec.
**Next optimisation:** debounce/coalesce the recommendation republish (e.g.
≤20/s) — the WebSocket feed doesn't need 400 updates/sec — which should push the
ingest knee well past 400/s with no change to recommendation freshness as
perceived by a human supervisor.

---

## 8. Observability

Structured JSON logging on every store-touching call, in the prescribed format
`{timestamp, stage, latency_ms, event_id, ...}` (`backend/logging_config.py`),
via a `stage_timer` async context manager. Endpoints return their own
`latency_ms` breakdown (per stage), the LLM agent logs `time_to_first_token`,
`total_latency`, and token usage (input/output/cache), and `/health` probes all
three stores concurrently. The dashboard's latency panel surfaces live
`recommendation_ms` and `retrieval_ms` as visible proof of the performance work.
