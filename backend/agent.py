"""LLM-powered explanation & query agent (Feature #5).

Two capabilities, both grounded and citation-forced:

- ``explain_recommendation`` — explains *why* a ranked recommendation sits where
  it does, grounded in the specific event, its correlated chain, the ranking
  factors, and matching SOP excerpts.
- ``answer_query`` — answers free-form supervisor questions using hybrid search
  over event history + the live operational state + SOP docs.

Latency engineering (the assignment's focus for the LLM layer):
- **Fast model** (`claude-haiku-4-5`) on the hot path — no extended thinking,
  no `effort` (errors on Haiku), so first token is quick.
- **Streaming** — tokens are forwarded to the client as they arrive; we record
  ``time_to_first_token`` separately from ``total_latency``.
- **Prompt caching** — the system prompt + SOP corpus are marked
  ``cache_control: ephemeral`` so repeated calls skip re-encoding them.
- **Application cache** — identical ``event_state`` hashes return the cached
  explanation from Redis without an LLM call at all.
- **Token usage** is logged for every call (input/output/cache).

Runs with **no API key**: when ``ANTHROPIC_API_KEY`` is unset, a deterministic
mock streamer produces a grounded, citation-bearing explanation so the whole
pipeline (streaming, caching, latency logging, dashboard) works end-to-end. Set
the key to switch to the real Haiku call — no code change.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import AsyncIterator

from rank_bm25 import BM25Okapi

from config import settings
from logging_config import get_logger

logger = get_logger(__name__)

# Lazy singletons.
_anthropic_client = None
_docs: list[dict] = []
_docs_bm25: BM25Okapi | None = None
_TOKEN_RE = re.compile(r"[a-z0-9]+")

SYSTEM_PROMPT = """You are the Nexusolve Manufacturing Operations Copilot. You \
help a plant supervisor understand why an action is the most important thing to \
act on right now, and answer questions about current plant state.

Rules:
- Be concise and decision-oriented. The supervisor is under time pressure.
- Ground every claim in the provided context. Do NOT invent facts, machine IDs, \
or numbers.
- Cite specific evidence inline for every claim using these markers:
  [event:<event_id>] for event data, [machine:<machine_id>] for a machine, and \
[doc:<doc_id>] for an SOP reference.
- If the context does not support an answer, say so plainly rather than guessing.
"""


# --------------------------------------------------------------------------- #
# SOP document corpus (loaded at startup)
# --------------------------------------------------------------------------- #
def load_docs() -> int:
    """Load SOP markdown docs from disk and build a BM25 index. Returns count."""
    global _docs, _docs_bm25
    docs_dir = Path(settings.docs_dir)
    if not docs_dir.is_dir():
        # Fallback for local (non-container) runs.
        alt = Path(__file__).resolve().parents[1] / "docs"
        docs_dir = alt if alt.is_dir() else docs_dir
    loaded: list[dict] = []
    # Only SOP documents — not ARCHITECTURE.md or other prose in /docs.
    for path in sorted(docs_dir.glob("SOP-*.md")) if docs_dir.is_dir() else []:
        text = path.read_text(encoding="utf-8")
        m = re.search(r"doc_id:\s*(\S+)", text)
        t = re.search(r"title:\s*(.+)", text)
        loaded.append({
            "doc_id": m.group(1) if m else path.stem,
            "title": t.group(1).strip() if t else path.stem,
            "text": text,
        })
    _docs = loaded
    if loaded:
        _docs_bm25 = BM25Okapi([_TOKEN_RE.findall(d["text"].lower()) for d in loaded])
    logger.info("sop docs loaded", extra={"stage": "startup", "count": len(loaded)})
    return len(loaded)


def retrieve_docs(query: str, k: int = 3) -> list[dict]:
    """BM25 retrieval over the SOP corpus (reliable without a real embedder)."""
    if not _docs or _docs_bm25 is None:
        return []
    scores = _docs_bm25.get_scores(_TOKEN_RE.findall(query.lower()))
    ranked = sorted(zip(_docs, scores), key=lambda x: x[1], reverse=True)
    return [d for d, s in ranked[:k] if s > 0]


def _get_client():
    global _anthropic_client
    if _anthropic_client is None and settings.anthropic_api_key:
        from anthropic import AsyncAnthropic  # imported lazily
        _anthropic_client = AsyncAnthropic(api_key=settings.anthropic_api_key)
    return _anthropic_client


# --------------------------------------------------------------------------- #
# Streaming primitive (real Haiku, or mock fallback)
# --------------------------------------------------------------------------- #
async def _stream_llm(
    user_content: str, doc_blocks: list[str]
) -> AsyncIterator[dict]:
    """Yield {type: 'delta'|'usage', ...} events from Haiku, or a mock.

    The system prompt + SOP doc blocks form the stable cached prefix; the
    per-request question goes last so the cache prefix is reused across calls.
    """
    client = _get_client()
    system = [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]
    for block in doc_blocks:
        system.append({"type": "text", "text": block, "cache_control": {"type": "ephemeral"}})

    if client is None:
        # Deterministic mock — still streams and still cites the provided ids.
        async for ev in _mock_stream(user_content):
            yield ev
        return

    # Live Haiku, with graceful degradation: if the API call fails (e.g. no
    # credit, bad key, transient network) before any tokens stream, fall back to
    # the grounded mock so the UI shows an answer instead of breaking the stream.
    streamed = False
    try:
        async with client.messages.stream(
            model=settings.llm_fast_model,
            max_tokens=settings.llm_max_tokens,
            system=system,
            messages=[{"role": "user", "content": user_content}],
        ) as stream:
            async for text in stream.text_stream:
                streamed = True
                yield {"type": "delta", "text": text}
            final = await stream.get_final_message()
            u = final.usage
            yield {"type": "usage", "usage": {
                "input_tokens": u.input_tokens,
                "output_tokens": u.output_tokens,
                "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
                "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
            }}
    except Exception as exc:  # noqa: BLE001
        logger.error("live LLM call failed; falling back to mock",
                     extra={"stage": "llm_call", "status": "error"})
        if not streamed:
            async for ev in _mock_stream(user_content):
                yield ev
        else:
            yield {"type": "delta", "text": "\n[live LLM response interrupted]"}
        yield {"type": "usage", "usage": {"error": str(exc)[:200]}}


async def _mock_stream(user_content: str) -> AsyncIterator[dict]:
    """Grounded, citation-bearing mock so the flow works with no API key."""
    eid = _first(re.findall(r'"event_id":\s*"([^"]+)"', user_content))
    mid = _first(re.findall(r'"machine_id":\s*"([^"]+)"', user_content))
    did = _first(re.findall(r"\[(SOP-\d+)\]", user_content))
    parts = ["**[mock LLM — set ANTHROPIC_API_KEY for live Haiku]** "]
    if eid:
        parts.append(f"This action is prioritised based on event [event:{eid}]")
    if mid:
        parts.append(f" on machine [machine:{mid}]")
    parts.append(". Its urgency, downstream impact, technician fit and recency "
                 "combine to the score shown")
    if did:
        parts.append(f", consistent with procedure [doc:{did}]")
    parts.append(". Verify the machine fault before restart and confirm a "
                 "skilled technician is dispatched.")
    text = "".join(parts)
    # Stream word-by-word to exercise the streaming path.
    for word in text.split(" "):
        yield {"type": "delta", "text": word + " "}
    approx = max(1, len(text) // 4)
    yield {"type": "usage", "usage": {
        "input_tokens": max(1, len(user_content) // 4),
        "output_tokens": approx, "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0, "mock": True}}


def _first(xs: list[str]) -> str | None:
    return xs[0] if xs else None


# --------------------------------------------------------------------------- #
# Context assembly
# --------------------------------------------------------------------------- #
def _doc_blocks(docs: list[dict]) -> list[str]:
    return [f"SOP reference [{d['doc_id']}] — {d['title']}:\n{d['text']}" for d in docs]


def _explain_context(recommendation: dict, event: dict, chain: list[dict]) -> str:
    return json.dumps({
        "task": "Explain why this recommendation is ranked where it is.",
        "recommendation": {
            "rank": recommendation.get("rank"),
            "score": recommendation.get("score"),
            "urgency": recommendation.get("urgency"),
            "factors": recommendation.get("factors"),
            "machine_id": recommendation.get("machine_id"),
        },
        "event": event,
        "correlated_chain": chain,
    }, indent=2)


def _event_state_hash(recommendation: dict, event: dict) -> str:
    blob = json.dumps({"r": recommendation, "e": event}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# Public entry points — async generators of SSE-ready event dicts
# --------------------------------------------------------------------------- #
async def explain_recommendation(
    clients, recommendation: dict, event: dict, chain: list[dict]
) -> AsyncIterator[dict]:
    """Stream a grounded explanation for one recommendation."""
    import db

    t0 = time.perf_counter()
    state_hash = _event_state_hash(recommendation, event)
    cache_key = f"{settings.explain_cache_prefix}:{state_hash}"

    cached = await clients.redis.get(cache_key)
    if cached:
        yield {"type": "meta", "cached": True}
        yield {"type": "delta", "text": cached}
        yield {"type": "done", "latency_ms": {
            "time_to_first_token": round((time.perf_counter() - t0) * 1000, 2),
            "total_latency": round((time.perf_counter() - t0) * 1000, 2)},
            "usage": {"cached": True}}
        logger.info("explain cache hit", extra={"stage": "llm_explain",
                    "status": "ok", "event_id": str(event.get("event_id"))})
        return

    docs = retrieve_docs(_explain_context(recommendation, event, chain), k=3)
    user_content = _explain_context(recommendation, event, chain)

    yield {"type": "meta", "cached": False,
           "cited_docs": [d["doc_id"] for d in docs]}

    ttft = None
    collected: list[str] = []
    usage = {}
    async for ev in _stream_llm(user_content, _doc_blocks(docs)):
        if ev["type"] == "delta":
            if ttft is None:
                ttft = round((time.perf_counter() - t0) * 1000, 2)
            collected.append(ev["text"])
            yield ev
        elif ev["type"] == "usage":
            usage = ev["usage"]

    full = "".join(collected)
    await clients.redis.set(cache_key, full, ex=settings.explain_cache_ttl_seconds)
    total = round((time.perf_counter() - t0) * 1000, 2)
    yield {"type": "done", "latency_ms": {
        "time_to_first_token": ttft or total, "total_latency": total}, "usage": usage}
    logger.info("explain generated", extra={
        "stage": "llm_explain", "latency_ms": total, "status": "ok",
        "event_id": str(event.get("event_id")),
        "ttft_ms": ttft, "output_tokens": usage.get("output_tokens")})


async def answer_query(clients, query: str) -> AsyncIterator[dict]:
    """Stream a grounded answer to a free-form supervisor query."""
    import db
    import search

    t0 = time.perf_counter()
    # Ground on hybrid search over history + live state + SOP docs.
    hits = await search.hybrid_search(clients, query=query, limit=6)
    open_events, technicians, total_open = await db.get_operational_state(clients)
    docs = retrieve_docs(query, k=3)
    retrieval_ms = round((time.perf_counter() - t0) * 1000, 2)

    context = json.dumps({
        "task": "Answer the supervisor's question using only this grounding.",
        "question": query,
        "retrieved_events": [h.payload for h in hits.results],
        "open_issue_count": total_open,
        "open_issues_sample": open_events[:10],
        "technicians": technicians,
    }, indent=2, default=str)

    yield {"type": "meta", "cached": False,
           "cited_docs": [d["doc_id"] for d in docs],
           "retrieval_ms": retrieval_ms,
           "search_latency_ms": hits.latency_ms}

    ttft = None
    usage = {}
    async for ev in _stream_llm(context, _doc_blocks(docs)):
        if ev["type"] == "delta":
            if ttft is None:
                ttft = round((time.perf_counter() - t0) * 1000, 2)
            yield ev
        elif ev["type"] == "usage":
            usage = ev["usage"]

    total = round((time.perf_counter() - t0) * 1000, 2)
    yield {"type": "done", "latency_ms": {
        "retrieval_ms": retrieval_ms, "time_to_first_token": ttft or total,
        "total_latency": total}, "usage": usage}
    logger.info("query answered", extra={
        "stage": "llm_query", "latency_ms": total, "status": "ok",
        "ttft_ms": ttft, "output_tokens": usage.get("output_tokens")})
