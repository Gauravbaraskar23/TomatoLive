"""Realtime gateway: Server-Sent Events.

GET /api/orders/{id}/track     (Accept: text/event-stream)
Auth: `Authorization: Bearer <jwt>` or `?token=<jwt>` (browsers' EventSource cannot set headers).

Why SSE rather than WebSocket: tracking is one-way (server -> client), SSE is plain HTTP, works
through proxies/CDNs, reconnects automatically, and needs no extra protocol layer.

Event types:  snapshot (first message) | status | assignment | location | rider_offline | payment
`location` carries {location:{lat,lng,ts}, eta_seconds, eta_at}; it arrives with every rider ping (~5 s).
The stream ends after a terminal status (DELIVERED / CANCELLED).

This is an ASYNC view: thousands of idle SSE connections cost memory, not threads.
"""
import asyncio
import json
import logging
import time

from asgiref.sync import sync_to_async
from django.http import StreamingHttpResponse
from django.views.decorators.http import require_GET

from common.auth import bearer_token, decode_token
from common.errors import APIError, error_response
from common.redis import get_async_redis
from orders.models import Order
from orders.views import can_view

from . import service

log = logging.getLogger(__name__)
KEEPALIVE_S = 15


def _sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _load_order(order_id):
    return Order.objects.select_related("restaurant").filter(pk=order_id).first()


def _visible(principal, order):
    return bool(order) and can_view(principal, order)


def _snapshot(order):
    return service.build_tracking(order)


@require_GET
async def track_order(request, order_id):
    try:
        token = bearer_token(request) or request.GET.get("token")
        if not token:
            return error_response(401, "UNAUTHENTICATED", "Authentication required",
                                  headers={"WWW-Authenticate": 'Bearer realm="tomato"'})
        principal, _ = decode_token(token)
    except APIError as e:
        return error_response(e.status_code, e.code, e.message, headers=e.headers)

    order = await sync_to_async(_load_order)(order_id)
    if not await sync_to_async(_visible)(principal, order):
        return error_response(404, "ORDER_NOT_FOUND", "Order not found")

    redis = get_async_redis()
    pubsub = redis.pubsub()
    await pubsub.subscribe(service.CHANNEL.format(order_id))  # subscribe BEFORE the snapshot: no gap
    snapshot = await sync_to_async(_snapshot)(order)

    async def stream():
        try:
            yield _sse("snapshot", snapshot)
            if snapshot["status"] in ("DELIVERED", "CANCELLED"):
                return
            last_sent = time.monotonic()
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg:
                    payload = json.loads(msg["data"])
                    yield _sse(payload["event"], payload["data"])
                    last_sent = time.monotonic()
                    if payload["data"].get("terminal"):
                        return
                elif time.monotonic() - last_sent > KEEPALIVE_S:
                    yield ": keepalive\n\n"
                    last_sent = time.monotonic()
        except asyncio.CancelledError:  # client went away
            raise
        finally:
            try:
                await pubsub.unsubscribe()
                await pubsub.aclose()
                await redis.aclose()
            except Exception:  # pragma: no cover
                log.debug("error closing SSE redis resources", exc_info=True)

    resp = StreamingHttpResponse(stream(), content_type="text/event-stream")
    resp["Cache-Control"] = "no-cache"
    resp["X-Accel-Buffering"] = "no"  # tell nginx not to buffer the stream
    return resp
