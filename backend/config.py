"""Central application settings, loaded from environment variables.

All defaults point at localhost so the backend can also be run outside Docker
(e.g. `uvicorn main:app --reload`) during development.
"""
from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Data stores
    database_url: str = "postgresql://nexus:nexus@localhost:5432/nexusolve"
    redis_url: str = "redis://localhost:6379/0"
    qdrant_url: str = "http://localhost:6333"

    # Vector store config
    qdrant_collection: str = "events"
    vector_size: int = 384  # matches BAAI/bge-small-en-v1.5
    embed_model: str = "BAAI/bge-small-en-v1.5"  # local fastembed model (CPU)

    # Rolling Redis cache config
    recent_events_key: str = "events:recent"
    recent_events_max: int = 500
    cache_ttl_seconds: int = 3600

    # Live-update pub/sub channel (WebSocket fan-out subscribes here)
    events_channel: str = "events:stream"
    # Correlation-chain cache (events sharing a correlation_id)
    correlation_key_prefix: str = "correlation"
    correlation_ttl_seconds: int = 86400

    # Rolling operational state (recommendation engine input)
    # Open issues live in a sorted set scored by static base priority, so the
    # ranking hot path reads only the top `candidate_window` candidates (O(log N + K))
    # instead of every open issue.
    open_zset_key: str = "state:open_zset"
    open_issue_prefix: str = "state:open"
    open_issue_ttl_seconds: int = 1800  # stale issues auto-expire (soft resolve)
    candidate_window: int = 50          # top-K candidates re-scored on the hot path
    technicians_key: str = "state:technicians"

    # Hybrid search
    bm25_corpus_limit: int = 2000  # max recent events scored per BM25 query

    # Short in-process cache for technician availability on the ranking hot path.
    # Trades up to this many seconds of availability staleness for fewer Redis ops.
    technician_cache_ttl_seconds: float = 2.0

    # Live recommendation feed (WebSocket fan-out subscribes here)
    recommendations_channel: str = "recommendations:stream"

    # LLM explanation / query agent
    anthropic_api_key: str = ""           # injected via env; empty -> mock mode
    llm_fast_model: str = "claude-haiku-4-5"    # latency-sensitive paths
    llm_deep_model: str = "claude-sonnet-4-6"   # deeper queries (reserved)
    llm_max_tokens: int = 1024
    docs_dir: str = "/docs"               # SOP documents (mounted in container)
    explain_cache_prefix: str = "explain"
    explain_cache_ttl_seconds: int = 3600

    # Logging
    log_level: str = "INFO"


settings = Settings()
