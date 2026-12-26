"""Glue between orders/dispatch/locations and the realtime gateway.

Fan-out is Redis pub/sub: one channel per order (`track:{order_id}`). Producers (HTTP workers,
Celery workers) just PUBLISH; every ASGI process holding an SSE connection SUBSCRIBEs. That
means the gateway can be scaled horizontally and producers never need to know who is listening.

A small per-order hash (`order:{id}:meta`) caches coordinates + status so a rider ping can
compute and publish an ETA without touching Postgres.
"""
import json
import time
from datetime import datetime, timezone

from common.redis import get_redis
from locations import store

from . import eta

CHANNEL = "track:{}"
META_TTL = 6 * 3600


def meta_key(order_id):
    return f"order:{order_id}:meta"


def publish(order_id, event, data):
    get_redis().publish(CHANNEL.format(order_id), json.dumps({"event": event, "data": data, "ts": time.time()}))


def sync_meta(order, rider_id=None):
    """(Re)write the cached facts needed for live ETA. `order.restaurant` must be loaded."""
    r = get_redis()
    mapping = {
        "status": order.status,
        "rlat": order.restaurant.lat or 0, "rlng": order.restaurant.lng or 0,
        "clat": order.delivery_lat, "clng": order.delivery_lng,
        "accepted_ts": order.accepted_at.timestamp() if order.accepted_at else 0,
        "rider_id": str(rider_id or order.rider_id or ""),
    }
    pipe = r.pipeline(transaction=False)
    pipe.hset(meta_key(order.id), mapping=mapping)
    pipe.expire(meta_key(order.id), META_TTL)
    pipe.execute()


def _eta_from_meta(meta, rider_latlng, speed, now):
    rest = (float(meta["rlat"]), float(meta["rlng"]))
    cust = (float(meta["clat"]), float(meta["clng"]))
    accepted = float(meta.get("accepted_ts") or 0)
    prep = eta.prep_remaining(meta["status"], accepted, now)
    return eta.estimate_eta_seconds(meta["status"], rider_latlng, rest, cust, speed, prep)


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def publish_rider_location(order_ids, rider_id, lat, lng, speed, now=None):
    """Called on every ping for the orders this rider carries."""
    if not order_ids:
        return
    now = now if now is not None else time.time()
    r = get_redis()
    pipe = r.pipeline(transaction=False)
    for oid in order_ids:
        pipe.hgetall(meta_key(oid))
    metas = pipe.execute()
    pipe = r.pipeline(transaction=False)
    for oid, meta in zip(order_ids, metas):
        if not meta:
            continue
        seconds = _eta_from_meta(meta, (lat, lng), speed, now)
        payload = {
            "order_id": oid, "rider_id": str(rider_id), "status": meta["status"],
            "location": {"lat": lat, "lng": lng, "ts": now},
            "eta_seconds": seconds,
            "eta_at": _iso(now + seconds) if seconds is not None else None,
        }
        pipe.publish(CHANNEL.format(oid), json.dumps({"event": "location", "data": payload, "ts": now}))
    pipe.execute()


def build_tracking(order, now=None):
    """Current tracking view of an order for GET /orders/:id and the SSE snapshot.
    Needs `order.restaurant` loaded."""
    now = now if now is not None else time.time()
    rider_loc = store.get_location(order.rider_id, now) if order.rider_id else None
    rest = (order.restaurant.lat or 0.0, order.restaurant.lng or 0.0)
    cust = (order.delivery_lat, order.delivery_lng)
    rider_latlng = (rider_loc["lat"], rider_loc["lng"]) if rider_loc else None
    prep = eta.prep_remaining(order.status, order.accepted_at.timestamp() if order.accepted_at else 0, now)
    seconds = eta.estimate_eta_seconds(order.status, rider_latlng, rest, cust,
                                       rider_loc["speed"] if rider_loc else None, prep)
    return {
        "order_id": str(order.id),
        "status": order.status,
        "rider_id": str(order.rider_id) if order.rider_id else None,
        "rider_location": ({"lat": rider_loc["lat"], "lng": rider_loc["lng"], "ts": rider_loc["ts"],
                            "online": rider_loc["online"]} if rider_loc else None),
        "eta_seconds": seconds,
        "eta_at": _iso(now + seconds) if seconds is not None else None,
    }
