"""Rider location store (Redis).

Why Redis and not Postgres: 10,000 riders x 1 ping /5s = 2,000 writes/s of data that is
only interesting for the next minute. Redis does that from memory in microseconds, and
GEOSEARCH answers "nearest riders" in O(N + log M) without any extra index work.

Keys
    riders:geo           GEO set      member = rider id, only ONLINE riders live here
    riders:seen          ZSET         rider id -> unix time of last ping (drives offline detection)
    rider:{id}:loc       HASH         lat, lng, ts, speed (EMA m/s) (TTL 1h)
    rider:{id}:orders    SET          ids of orders th rider is delivering (for live tracking)
    
A ping is 2 pipelined round trips and ZERO database queries.
"""
import time

from django.conf import settings

from common.geo import haversine_m
from common.redis import get_redis

GEO = "riders:geo"
SEEN = "riders:seen"


def loc_key(rider_id):
    return f"rider:{rider_id}:loc"


def rider_orders_key(rider_id):
    return f"rider:{rider_id}:orders"


# Atomically drop every rider whose last ping is older than the cutoff from BOTH structures.
# Doing it in Lua means a ping that lands mid-sweep can never be half-removed.
_SWEEP_LUA = """
local ids = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[1], 'LIMIT', 0, 2000)
if #ids > 0 then
    redis.call('ZREM', KEYS[1], unpack(ids))
    redis.call('ZREM', KEYS[2], unpack(ids))
end
return ids
"""


def _next_speed(prev, lat, lng, now):
    """Smoothed speed (m/s) from consecutive pings; used for the ETA."""
    prev_lat, prev_lng, prev_ts, prev_speed = prev
    if prev_lat is None or prev_ts is None:
        return None
    dt = now - float(prev_ts)
    if dt < 1 or dt > 60:
        return float(prev_speed) if prev_speed else None
    inst = haversine_m(float(prev_lat), float(prev_lng), lat, lng) / dt
    if inst > 40:    # >144 km/h: GPS jump, ignore
        return float(prev_speed) if prev_speed else None
    return inst if not prev_speed else 0.3 * inst + 0.7 * float(prev_speed)


def record_ping(rider_id, lat, lng, now=None):
    """Store one ping. Returns (speed_mps_or_None, [order ids this rider is carrying])."""
    r = get_redis()
    now = now if now is not None else time.time()
    rid = str(rider_id)
    
    pipe = r.pipeline(transaction=False)
    pipe.hmget(loc_key(rid), "lat", "lng", "ts", "speed")
    pipe.smembers(rider_orders_key(rid))
    prev, order_ids = pipe.execute()
    
    speed = _next_speed(prev, lat, lng, now)

    pipe = r.pipeline(transaction=False)
    pipe.geoadd(GEO, (lng, lat, rid))
    pipe.zadd(SEEN, {rid:now})
    mapping = {"lat": lat, "lng": lng, "ts": now}
    if speed is not None:
        mapping["speed"] = speed
    pipe.hset(loc_key(rid), mapping=mapping)
    pipe.expire(loc_key(rid), 3600)
    pipe.execute()
    return speed, list(order_ids)


def sweep_offline(now=None):
    """Remove riders silent for > RIDER_OFFLINE_AFTER_SECONDS. Returns the removed rider ids."""
    now = now if now is not None else time.time()
    cutoff = now - settings.RIDER_OFFLINE_AFTER_SECONDS
    removed = []
    r = get_redis()
    while True:
        ids = r.eval(_SWEEP_LUA, 2, GEO, SEEN, cutoff)
        removed.extend(ids)
        if len(ids) < 2000:
            return removed
        
        
def go_offline(rider_id):
    r = get_redis()
    pipe = r.pipeline(transaction=False)
    pipe.zrem(GEO, str(rider_id))
    pipe.zrem(SEEN, str(rider_id))
    pipe.execute()
    

def nearby(lat, lng, radius_km, count=60, now=None):
    """Nearest ONLINE riders, as [(rider_id, distance_m)], closest first.
    
    GEOSEARCH can still return a rider whose last ping is 61s old if the sweeper has not
    run yet, so we double-check freshness against the `seen` zset.
    """
    r = get_redis()
    now = now if now is not None else time.time()
    found = r.geosearch(GEO, longitude=lng, latitude=lat, radius=radius_km, unit="km",
                        sort="ASC", count=count, withdist=True)
    if not found:
        return []
    ids = [m for m, _ in found]
    seen = r.zmscore(SEEN, ids)
    cutoff = now - settings.RIDER_OFFLINE_AFTER_SECONDS
    return [(m, d * 1000.0) for (m, d), ts in zip(found, seen) if ts is not None and ts >= cutoff]


def get_location(rider_id, now=None):
    """Latest known position, or None. `online` is False if the rider went silent."""
    now = now if now is not None else time.time()
    h = get_redis().hgetall(loc_key(rider_id))
    if not h:
        return None
    ts = float(h["ts"])
    return {
        "lat": float(h["lat"]), "lng": float(h["lng"]), "ts": ts,
        "speed": float(h["speed"]) if "speed" in h else None,
        "online": (now - ts) <= settings.RIDER_OFFLINE_AFTER_SECONDS,
    }
    
    
def online_rider_ids(now=None):
    now = now if now is not None else time.time()
    return get_redis().zrangebyscore(SEEN, now - settings.RIDER_OFFLINE_AFTER_SECONDS, "+inf")


def add_rider_order(rider_id, order_id):
    get_redis().sadd(rider_orders_key(rider_id), str(order_id))


def remove_rider_order(rider_id, order_id):
    get_redis().srem(rider_orders_key(rider_id), str(order_id))
        
    