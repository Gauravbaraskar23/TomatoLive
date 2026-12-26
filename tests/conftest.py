import json
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connections
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import RiderProfile, Role, User
from common.auth import issue_token
from common.redis import get_redis
from locations import store

CENTER = (22.7196, 75.8577)  # Indore


@pytest.fixture(autouse=True)
def clean_redis():
    r = get_redis()
    r.flushdb()
    yield
    r.flushdb()


class Api:
    """Thin wrapper over DRF's test client: api.post(path, token, body, headers...)."""

    def __init__(self):
        self.c = APIClient()

    def _go(self, method, path, token=None, body=None, **headers):
        extra = {f"HTTP_{k.upper().replace('-', '_')}": v for k, v in headers.items()}
        if token:
            extra["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        kwargs = dict(extra)
        if body is not None:
            kwargs.update(data=json.dumps(body), content_type="application/json")
        return getattr(self.c, method)(path, **kwargs)

    def get(self, path, token=None, **h):
        return self._go("get", path, token, **h)

    def post(self, path, token=None, body=None, **h):
        return self._go("post", path, token, body if body is not None else {}, **h)


@pytest.fixture
def api():
    return Api()


class Actor:
    def __init__(self, user):
        self.user = user
        self.id = str(user.id)
        self.token = issue_token(user.id, user.role)


def make_user(role, lat=CENTER[0], lng=CENTER[1], capacity=2):
    uid = uuid.uuid4()
    u = User.objects.create(id=uid, email=f"{role}-{uid.hex[:10]}@t.local", name=role, role=role, lat=lat, lng=lng, password="!")
    if role == Role.RIDER:
        RiderProfile.objects.create(user=u, capacity=capacity)
    return Actor(u)


def offset(lat, lng, north_m=0, east_m=0):
    return lat + north_m / 111_000, lng + east_m / (111_000 * 0.92)


def make_rider_at(north_m=0, east_m=0, capacity=2, ping=True):
    lat, lng = offset(*CENTER, north_m, east_m)
    r = make_user(Role.RIDER, lat, lng, capacity)
    if ping:
        store.record_ping(r.id, lat, lng)
    return r


@pytest.fixture
def world(db):
    return type("W", (), {"customer": make_user(Role.CUSTOMER), "restaurant": make_user(Role.RESTAURANT),
                          "admin": make_user(Role.ADMIN)})


def place_order(api, customer, restaurant, key=None, **extra):
    body = {"restaurant_id": restaurant.id, "items": [{"name": "Pizza", "quantity": 2, "price": 150}], **extra}
    return api.post("/api/orders", customer.token, body, **{"Idempotency-Key": key or uuid.uuid4().hex})


def make_ready_order(api, customer, restaurant):
    """Drive a fresh order PLACED -> paid -> ACCEPTED -> READY through the real API. Returns order id."""
    oid = place_order(api, customer, restaurant).json()["id"]
    assert api.post(f"/api/payments/mock/charge/{oid}", customer.token).status_code == 200
    assert api.post(f"/api/orders/{oid}/status", restaurant.token, {"status": "ACCEPTED"}).status_code == 200
    assert api.post(f"/api/orders/{oid}/status", restaurant.token, {"status": "READY"}).status_code == 200
    return oid


def run_parallel(fn, args_list, workers=16):
    """Run fn(*args) for each args in parallel threads; closes each thread's DB connections."""

    def wrapped(args):
        try:
            return fn(*args)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(wrapped, args_list))
