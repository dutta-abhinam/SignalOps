"""Structured JSON logging with per-stage latency tracking.

Every log line is a single JSON object. The latency rules require that any
function touching Postgres / Redis / Qdrant emits a record carrying at least
``stage`` and ``latency_ms`` (plus ``event_id`` where one exists).

Usage::

    logger = get_logger(__name__)

    async with stage_timer(logger, "postgres_write", event_id=eid):
        await pool.execute(...)

    # or as a decorator
    @track_latency("qdrant_search")
    async def search(...): ...
"""
from __future__ import annotations

import functools
import json
import logging
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Iterator, TypeVar

# Fields we promote to top-level keys in the JSON log line when present on the
# LogRecord (passed via ``extra=...``).
_PROMOTED_FIELDS = (
    "stage",
    "latency_ms",
    "event_id",
    "event_type",
    "machine_id",
    "status",
    "count",
)


class JsonFormatter(logging.Formatter):
    """Render LogRecords as compact single-line JSON."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        for field in _PROMOTED_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str)


def setup_logging(level: str = "INFO") -> None:
    """Configure the root logger to emit JSON to stdout. Idempotent."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())

    # Route uvicorn's loggers through our JSON handler too.
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 2)


@asynccontextmanager
async def stage_timer(
    logger: logging.Logger,
    stage: str,
    event_id: str | None = None,
    **extra: Any,
) -> AsyncIterator[None]:
    """Time an async block and log ``{stage, latency_ms, event_id, ...}``."""
    start = time.perf_counter()
    status = "ok"
    try:
        yield
    except Exception:
        status = "error"
        logger.exception(
            "stage failed",
            extra={"stage": stage, "latency_ms": _elapsed_ms(start),
                   "event_id": event_id, "status": status, **extra},
        )
        raise
    else:
        logger.info(
            "stage complete",
            extra={"stage": stage, "latency_ms": _elapsed_ms(start),
                   "event_id": event_id, "status": status, **extra},
        )


@contextmanager
def stage_timer_sync(
    logger: logging.Logger,
    stage: str,
    event_id: str | None = None,
    **extra: Any,
) -> Iterator[None]:
    """Synchronous variant of :func:`stage_timer`."""
    start = time.perf_counter()
    try:
        yield
    finally:
        logger.info(
            "stage complete",
            extra={"stage": stage, "latency_ms": _elapsed_ms(start),
                   "event_id": event_id, **extra},
        )


F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


def track_latency(stage: str) -> Callable[[F], F]:
    """Decorator that wraps an async function in a :func:`stage_timer`."""

    def decorator(func: F) -> F:
        logger = get_logger(func.__module__)

        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            event_id = kwargs.get("event_id")
            async with stage_timer(logger, stage, event_id=event_id):
                return await func(*args, **kwargs)

        return wrapper  # type: ignore[return-value]

    return decorator
