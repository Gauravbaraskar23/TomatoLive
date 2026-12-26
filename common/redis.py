import redis 
import redis.asyncio as aioredis
from django.conf import settings

_pool = None
_pool_url = None


def get_redis():
    """Shared sync client (connection pool is process-wide and thread safe)."""
    global _pool, _pool_url
    if _pool is None or _pool_url != settings.REDIS_URL:
        _pool = redis.ConnectionPool.from_url(settings.REDIS_URL, decode_responses=True, max_connections=200)
        _pool_url = settings.REDIS_URL
    return redis.Redis(connection_pool=_pool)


def get_async_redis():
    """One client per SSE connection (closed by the caller)."""
    return aioredis.from_url(settings.REDIS_URL, decode_responses=True)
