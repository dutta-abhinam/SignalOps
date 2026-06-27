"""Nexusolve Manufacturing Copilot — FastAPI application entrypoint."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

import agent
import db
from config import settings
from ingestion import router as ingestion_router
from logging_config import get_logger, setup_logging
from models import HealthResponse
from ws import router as ws_router

setup_logging(settings.log_level)
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("starting up", extra={"stage": "startup"})
    app.state.clients = await db.init_clients()
    agent.load_docs()  # load SOP corpus + build BM25 index for grounding
    try:
        yield
    finally:
        await db.close_clients(app.state.clients)


app = FastAPI(title="Nexusolve Manufacturing Copilot", version="0.1.0", lifespan=lifespan)
# Dashboard runs on a different origin (Vite dev server) — allow it.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(ingestion_router)
app.include_router(ws_router)


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    clients: db.Clients = app.state.clients
    services = await db.ping_all(clients)
    status = "ok" if all(v == "ok" for v in services.values()) else "degraded"
    return HealthResponse(status=status, services=services)


# Serve the built React dashboard from the same origin when present (single-
# container / Hugging Face deploy). API routes + /ws are registered above, so
# they take precedence; this mount catches "/" and static assets only.
_dist = os.getenv("FRONTEND_DIST")
if _dist and os.path.isdir(_dist):
    app.mount("/", StaticFiles(directory=_dist, html=True), name="frontend")
else:
    @app.get("/")
    async def root() -> dict[str, str]:
        return {"service": "nexusolve-backend", "docs": "/docs", "health": "/health"}
