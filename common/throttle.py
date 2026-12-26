"""Rate limiting (bonus): fixed one-minute window counters in Redis, per user (or IP if anonymous).

Each view can set `throttle_scope`; limits live in settings.RATE_LIMITS. If Redis is down we
fail OPEN: losing rate limiting is better than losing the API.
"""
import logging
import time

import redis
from django.conf import settings
from rest_framework.throttling import BaseThrottle

from .redis import get_redis

log = logging.getLogger(__name__)


class RedisRateThrottle(BaseThrottle):
    def allow_request(self, request, view):
        self._wait = None
        if not settings.RATE_LIMIT_ENABLED:
            return True
        scope = getattr(view, "throttle_scope", "default")
        limit = settings.RATE_LIMITS.get(scope, settings.RATE_LIMITS["default"])
        ident = getattr(request.user, "id", None) or self.get_ident(request)
        now = time.time()
        key = f"rl:{scope}:{ident}:{int(now // 60)}"
        try:
            r = get_redis()
            pipe = r.pipeline()
            pipe.incr(key)
            pipe.expire(key, 70)
            count, _ = pipe.execute()
        except redis.RedisError:
            log.warning("rate limiter unavailable, falling open")
            return True
        if count > limit:
            self._wait = 60 - (now % 60)
            return False
        return True
    
    def wait(self):
        return self._wait
    
    
    