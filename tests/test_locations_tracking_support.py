"""M3 (locations), M5 (tracking/ETA) and M7 (AI support) tests."""
import json
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from accounts.models import Role
from common.redis import get_redis
from dispatch.models import Offer
from locations import store
from ops.delays import classify_order
from orders.models import Order, OrderEvent
from support import agent
from tracking import eta, service as tracking

from .conftest import CENTER, make_ready_order, make_rider_at, make_user, offset, place_order

pytestmark = pytest.mark.django_db(transaction=True)


# ------------------------------------------------------------------ M3
def test_ping_endpoint_stores_and_validates(api):
    rider = make_user(Role.RIDER)
    r = api.post(f"/api/riders/{rider.id}/location", rider.token, {"lat": 22.72, "lng": 75.86})
    assert r.status_code == 200
    assert store.get_location(rider.id)["lat"] == 22.72
    assert api.post(f"/api/riders/{rider.id}/location", rider.token, {"lat": 200, "lng": 1}).status_code == 422
    other = make_user(Role.RIDER)
    assert api.post(f"/api/riders/{other.id}/location", rider.token, {"lat": 22.7, "lng": 75.8}).status_code == 403
    cust = make_user(Role.CUSTOMER)
    assert api.post(f"/api/riders/{rider.id}/location", cust.token, {"lat": 22.7, "lng": 75.8}).status_code == 403


def test_ping_does_no_database_queries(api, django_assert_num_queries):
    rider = make_user(Role.RIDER)
    with django_assert_num_queries(0):
        assert api.post(f"/api/riders/{rider.id}/location", rider.token, {"lat": 22.72, "lng": 75.86}).status_code == 200


def test_nearest_query_sorted_and_radius_limited():
    a = make_rider_at(north_m=500)
    b = make_rider_at(north_m=100)
    far = make_rider_at(north_m=20_000)
    found = store.nearby(*CENTER, radius_km=5)
    assert [rid for rid, _ in found] == [b.id, a.id]
    assert 90 < found[0][1] < 110
    assert far.id not in [rid for rid, _ in found]


def test_silent_riders_go_offline_after_60s():
    quiet = make_rider_at(north_m=100)
    active = make_rider_at(north_m=200)
    t0 = time.time()
    store.record_ping(active.id, *offset(*CENTER, 200, 0), now=t0 + 50)
    # at t0+59 both online; at t0+61 only the rider who pinged at +50 is
    assert {r for r, _ in store.nearby(*CENTER, 5, now=t0 + 59)} == {quiet.id, active.id}
    assert {r for r, _ in store.nearby(*CENTER, 5, now=t0 + 61)} == {active.id}   # lazily filtered even before the sweep
    removed = store.sweep_offline(now=t0 + 61)
    assert removed == [quiet.id]
    assert store.get_location(quiet.id, now=t0 + 61)["online"] is False
    assert {r for r, _ in store.nearby(*CENTER, 5, now=t0 + 61)} == {active.id}
    # coming back online
    store.record_ping(quiet.id, *offset(*CENTER, 100, 0), now=t0 + 70)
    assert quiet.id in {r for r, _ in store.nearby(*CENTER, 5, now=t0 + 70)}


def test_ping_speed_estimate_is_smoothed():
    rid = make_user(Role.RIDER).id
    lat, lng = CENTER
    t = 1_000_000.0
    store.record_ping(rid, lat, lng, now=t)
    for i in range(1, 6):  # 50 m every 5 s = 10 m/s
        speed, _ = store.record_ping(rid, *offset(lat, lng, 50 * i, 0), now=t + 5 * i)
    assert 9 < speed < 11


# ------------------------------------------------------------------ M5: ETA + realtime events
def test_eta_math_is_sensible():
    rest, cust = offset(*CENTER, 0, 0), offset(*CENTER, 3000, 0)
    # picked up, rider 3 km (straight) from customer at 5.5 m/s with 1.35 road factor ~ 12.3 min + 1 min handover
    s = eta.estimate_eta_seconds("PICKED_UP", rest, rest, cust, speed=None)
    assert 12 * 60 < s < 15 * 60
    near = eta.estimate_eta_seconds("PICKED_UP", offset(*CENTER, 2900, 0), rest, cust)
    assert near < s  # closer -> smaller ETA
    assert eta.estimate_eta_seconds("DELIVERED", None, rest, cust) == 0
    assert eta.estimate_eta_seconds("CANCELLED", None, rest, cust) is None
    # still cooking: ETA is at least the remaining prep time
    assert eta.estimate_eta_seconds("ACCEPTED", rest, rest, cust, prep_remaining_s=900) > 900


def test_ping_publishes_location_and_shrinking_eta(api, world):
    rider = make_rider_at(north_m=200)
    oid = make_ready_order(api, world.customer, world.restaurant)
    offer = Offer.objects.get(order_id=oid)
    assert api.post(f"/api/riders/{rider.id}/offers/{offer.id}/accept", rider.token).status_code == 200
    api.post(f"/api/orders/{oid}/status", rider.token, {"status": "PICKED_UP"})

    ps = get_redis().pubsub()
    ps.subscribe(tracking.CHANNEL.format(oid))
    ps.get_message(timeout=1)  # subscribe confirmation

    etas = []
    # rider drives from the restaurant towards the customer (delivery default = customer location = CENTER)
    for i, north in enumerate([3000, 2500, 2000, 1500]):
        lat, lng = offset(*CENTER, north, 0)
        assert api.post(f"/api/riders/{rider.id}/location", rider.token, {"lat": lat, "lng": lng}).status_code == 200
    msgs = []
    while True:
        m = ps.get_message(timeout=0.5)
        if not m:
            break
        msgs.append(json.loads(m["data"]))
    locs = [m for m in msgs if m["event"] == "location"]
    assert len(locs) == 4
    etas = [m["data"]["eta_seconds"] for m in locs]
    assert etas == sorted(etas, reverse=True) and etas[0] > etas[-1]
    assert locs[-1]["data"]["location"]["lat"] == pytest.approx(offset(*CENTER, 1500, 0)[0])
    # GET /orders/:id carries the same live view
    tr = api.get(f"/api/orders/{oid}", world.customer.token).json()["tracking"]
    assert tr["rider_location"]["online"] is True and tr["eta_seconds"] > 0

    # status changes are pushed too, and DELIVERED is flagged terminal
    api.post(f"/api/orders/{oid}/status", rider.token, {"status": "DELIVERED"})
    m = ps.get_message(timeout=1)
    assert json.loads(m["data"])["event"] == "status" and json.loads(m["data"])["data"]["terminal"] is True


# ------------------------------------------------------------------ M7: support + delay classification
def _bare_order(world, status="PLACED"):
    return Order.objects.create(customer_id=world.customer.id, restaurant_id=world.restaurant.id, total=100, items=[],
                                delivery_lat=22.72, delivery_lng=75.86, status=status)


def test_support_where_is_my_order_is_grounded(api, world):
    rider = make_rider_at(north_m=200)
    oid = make_ready_order(api, world.customer, world.restaurant)
    offer = Offer.objects.get(order_id=oid)
    api.post(f"/api/riders/{rider.id}/offers/{offer.id}/accept", rider.token)
    r = api.post("/api/support/ask", world.customer.token, {"question": "Where is my order?"})
    assert r.status_code == 200
    body = r.json()
    assert body["order_id"] == oid and body["facts"]["status"] == "READY" and body["mode"] == "rules"
    assert "ready" in body["answer"].lower() and "rider" in body["answer"].lower()
    assert [c["tool"] for c in body["tool_calls"]] == ["get_order_status", "get_live_tracking"]
    api.post(f"/api/orders/{oid}/status", rider.token, {"status": "PICKED_UP"})
    body = api.post("/api/support/ask", world.customer.token, {"question": "where is my order", "order_id": oid}).json()
    assert body["facts"]["status"] == "PICKED_UP" and "on the way" in body["answer"]


def test_support_never_invents_status(api, world):
    o = _bare_order(world, "PLACED")
    body = api.post("/api/support/ask", world.customer.token, {"question": "where is my order?"}).json()
    assert body["facts"]["status"] == "PLACED"
    assert "delivered" not in body["answer"].lower() and "on the way" not in body["answer"]
    assert "payment" in body["answer"].lower()
    # a customer with no orders gets an honest "can't find", not a made-up status
    nobody = make_user(Role.CUSTOMER)
    body = api.post("/api/support/ask", nobody.token, {"question": "where is my order?"}).json()
    assert body["order_id"] is None and body["tool_calls"] == [] and "could not find" in body["answer"]
    # someone else's order is invisible
    r = api.post("/api/support/ask", nobody.token, {"question": "where is it", "order_id": str(o.id)})
    assert r.status_code == 404
    assert api.post("/api/support/ask", world.customer.token, {"question": ""}).status_code == 422


def test_support_why_is_it_late_uses_delay_classifier(api, world):
    o = _bare_order(world, "READY")
    past = timezone.now() - timedelta(minutes=70)
    Order.objects.filter(pk=o.pk).update(created_at=past)
    for typ, mins in (("PLACED", 70), ("PAYMENT_SUCCEEDED", 69), ("ACCEPTED", 68), ("READY", 40)):
        e = OrderEvent.objects.create(order=o, type=typ)
        OrderEvent.objects.filter(pk=e.pk).update(at=timezone.now() - timedelta(minutes=mins))
    body = api.post("/api/support/ask", world.customer.token, {"question": "Why is my order late?"}).json()
    assert body["intent"] == "delay" and body["facts"]["delay"]["is_late"] is True
    # READY 40 min ago and still no rider: dispatch is the worst stage
    assert body["facts"]["delay"]["reason"] == "NO_RIDER_AVAILABLE"
    assert "rider" in body["answer"] and "min later" in body["answer"]
    assert "analyze_delay" in [c["tool"] for c in body["tool_calls"]]


def test_support_on_time_order_is_not_called_late(api, world):
    _bare_order(world, "ACCEPTED")
    body = api.post("/api/support/ask", world.customer.token, {"question": "why is it taking so long?"}).json()
    assert body["facts"]["delay"]["is_late"] is False and "not late" in body["answer"]


def test_delay_classifier_picks_worst_stage(world):
    o = _bare_order(world, "DELIVERED")
    base = timezone.now() - timedelta(minutes=80)
    Order.objects.filter(pk=o.pk).update(created_at=base)
    o.refresh_from_db()
    plan = [("PLACED", 0), ("PAYMENT_SUCCEEDED", 1), ("ACCEPTED", 2), ("READY", 12), ("RIDER_ASSIGNED", 13),
            ("PICKED_UP", 16), ("DELIVERED", 75)]  # transit = 59 min vs 25 budget
    for typ, m in plan:
        e = OrderEvent.objects.create(order=o, type=typ)
        OrderEvent.objects.filter(pk=e.pk).update(at=base + timedelta(minutes=m))
    c = classify_order(o)
    assert c["is_late"] and c["reason"] == "TRANSIT_DELAY" and c["stage_seconds"]["transit"] == 59 * 60


def test_admin_delay_report(api, world):
    o = _bare_order(world, "ACCEPTED")
    Order.objects.filter(pk=o.pk).update(created_at=timezone.now() - timedelta(minutes=90))
    r = api.get("/api/admin/ops/delays", world.admin.token).json()
    assert r["late_count"] == 1 and sum(r["by_reason"].values()) == 1


class _FakeLLM:
    """Scripted stand-in for the Anthropic client: one tool call, then a final answer."""

    def __init__(self, final_text):
        self.final_text, self.calls = final_text, 0
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        if self.calls == 1:
            blk = SimpleNamespace(type="tool_use", id="tu_1", name="get_order_status", input={"order_id": kw["messages"][0]["content"].split()[2]})
            return SimpleNamespace(stop_reason="tool_use", content=[blk])
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=self.final_text)])


def test_llm_path_uses_tools_and_guard_rejects_contradiction(api, world, settings, monkeypatch):
    settings.ANTHROPIC_API_KEY = "test-key"
    _bare_order(world, "ACCEPTED")
    monkeypatch.setattr(agent, "get_client", lambda: _FakeLLM("The restaurant is preparing your order."))
    body = api.post("/api/support/ask", world.customer.token, {"question": "where is my order?"}).json()
    assert body["mode"] == "llm" and body["answer"] == "The restaurant is preparing your order."
    assert body["tool_calls"][0]["tool"] == "get_order_status" and body["tool_calls"][0]["ok"] is True
    # a hallucinated "delivered" is discarded in favour of the grounded answer
    monkeypatch.setattr(agent, "get_client", lambda: _FakeLLM("Good news, your order was delivered!"))
    body = api.post("/api/support/ask", world.customer.token, {"question": "where is my order?"}).json()
    assert body["mode"] == "rules" and "delivered" not in body["answer"].lower()
    # an API outage falls back too
    monkeypatch.setattr(agent, "get_client", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert api.post("/api/support/ask", world.customer.token, {"question": "where is my order?"}).json()["mode"] == "rules"


# ------------------------------------------------------------------ rate limiting (bonus)
def test_rate_limit_returns_429(api, world, settings):
    settings.RATE_LIMIT_ENABLED = True
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "orders_create": 3}
    codes = [place_order(api, world.customer, world.restaurant).status_code for _ in range(5)]
    assert codes == [201, 201, 201, 429, 429]
    r = place_order(api, world.customer, world.restaurant)
    assert r.json()["error"]["code"] == "RATE_LIMITED" and int(r["Retry-After"]) >= 1
    # another customer is unaffected
    assert place_order(api, make_user(Role.CUSTOMER), world.restaurant).status_code == 201


def test_eval_actors_hook(api, settings):
    r = api.post("/api/eval/actors", body={"riders": 3, "restaurants": 2, "customers": 4, "near": {"lat": 22.7, "lng": 75.8}, "rider_capacity": 2})
    assert r.status_code == 200
    b = r.json()
    assert len(b["riders"]) == 3 and len(b["restaurants"]) == 2 and len(b["customers"]) == 4
    assert set(b["riders"][0]) == {"id", "token", "capacity"} and b["riders"][0]["capacity"] == 2
    rider = b["riders"][0]
    assert api.post(f"/api/riders/{rider['id']}/location", rider["token"], {"lat": 22.7, "lng": 75.8}).status_code == 200
    assert api.get(f"/api/riders/{rider['id']}/offers", rider["token"]).json() == {"offers": []}
    settings.EVAL_ENABLED = False
    assert api.post("/api/eval/actors", body={"near": {"lat": 1, "lng": 1}}).status_code == 404
