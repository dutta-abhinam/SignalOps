"""WebSocket live feeds.

Two channels, both backed by Redis pub/sub so they fan out across all uvicorn
workers regardless of which worker ingested the event:

- ``/ws/events`` — every ingested event (event timeline).
- ``/ws/recommendations`` — a fresh ranked recommendation set, pushed whenever
  the operational state changes (the ingestion path republishes after any
  state-changing event).
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

import db
from config import settings
from logging_config import get_logger

logger = get_logger(__name__)
router = APIRouter()


async def _pump(websocket: WebSocket, channel: str, label: str) -> None:
    await websocket.accept()
    clients: db.Clients = websocket.app.state.clients
    pubsub = clients.redis.pubsub()
    await pubsub.subscribe(channel)
    logger.info("ws connected", extra={"stage": f"ws_connect_{label}", "status": "ok"})
    try:
        while True:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=1.0
            )
            if message is not None and message.get("type") == "message":
                await websocket.send_text(message["data"])
            else:
                await asyncio.sleep(0.01)
    except WebSocketDisconnect:
        logger.info("ws disconnected",
                    extra={"stage": f"ws_disconnect_{label}", "status": "ok"})
    except Exception:  # noqa: BLE001
        logger.exception("ws error",
                         extra={"stage": f"ws_error_{label}", "status": "error"})
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.aclose()


@router.websocket("/ws/events")
async def events_feed(websocket: WebSocket) -> None:
    await _pump(websocket, settings.events_channel, "events")


@router.websocket("/ws/recommendations")
async def recommendations_feed(websocket: WebSocket) -> None:
    # Send the current snapshot immediately so a fresh client isn't blank until
    # the next state change, then stream live updates.
    await websocket.accept()
    clients: db.Clients = websocket.app.state.clients
    pubsub = clients.redis.pubsub()
    await pubsub.subscribe(settings.recommendations_channel)
    logger.info("ws connected", extra={"stage": "ws_connect_recs", "status": "ok"})
    try:
        import ranking
        snapshot = await ranking.generate_recommendations(clients, top_n=5)
        await websocket.send_text(snapshot.model_dump_json())
        while True:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=1.0
            )
            if message is not None and message.get("type") == "message":
                await websocket.send_text(message["data"])
            else:
                await asyncio.sleep(0.01)
    except WebSocketDisconnect:
        logger.info("ws disconnected",
                    extra={"stage": "ws_disconnect_recs", "status": "ok"})
    except Exception:  # noqa: BLE001
        logger.exception("ws error", extra={"stage": "ws_error_recs", "status": "error"})
    finally:
        await pubsub.unsubscribe(settings.recommendations_channel)
        await pubsub.aclose()
