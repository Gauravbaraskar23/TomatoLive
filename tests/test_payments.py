"""M6: signed webhook, forged/replayed events rejected, idempotent processing."""
import json
import time
import uuid

import pytest

from orders.models import Order
from payments import services
from payments.models import WebhookEvent

from .conftest import Api, place_order, run_parallel

pytestmark = pytest.mark.django_db(transaction=True)
SECRET = "whsec_aiopen_r2_test"


def signed_post(api, body: dict, secret=SECRET, t=None, raw=None):
    raw = raw if raw is not None else json.dumps(body).encode()
    header = services.sign(raw, secret=secret, t=t)
    return api.c.post("/api/payments/webhook", data=raw, content_type="application/json", HTTP_X_SIGNATURE=header)


def event(order, amount=None, eid=None):
    return {"id": eid or f"evt_{uuid.uuid4().hex}", "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": order["total"] if amount is None else amount}}


def test_valid_webhook_marks_paid_and_allows_accept(api, world):
    order = place_order(api, world.customer, world.restaurant).json()
    r = signed_post(api, event(order))
    assert r.status_code == 200 and r.json()["status"] == "processed"
    assert Order.objects.get(pk=order["id"]).payment_status == "PAID"
    assert api.post(f"/api/orders/{order['id']}/status", world.restaurant.token, {"status": "ACCEPTED"}).status_code == 200


def test_forged_signature_rejected(api, world):
    order = place_order(api, world.customer, world.restaurant).json()
    r = signed_post(api, event(order), secret="whsec_wrong")
    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_SIGNATURE"
    assert Order.objects.get(pk=order["id"]).payment_status == "UNPAID"
    # missing / malformed header
    assert api.c.post("/api/payments/webhook", data=json.dumps(event(order)), content_type="application/json").status_code == 401
    assert api.c.post("/api/payments/webhook", data=json.dumps(event(order)), content_type="application/json",
                      HTTP_X_SIGNATURE="nonsense").status_code == 401


def test_tampered_body_rejected(api, world):
    order = place_order(api, world.customer, world.restaurant).json()
    raw = json.dumps(event(order)).encode()
    header = services.sign(raw)
    tampered = raw.replace(b'"amount"', b'"amount" ')  # one extra space changes the signed bytes
    r = api.c.post("/api/payments/webhook", data=tampered, content_type="application/json", HTTP_X_SIGNATURE=header)
    assert r.status_code == 401


def test_stale_timestamp_rejected_as_replay(api, world):
    order = place_order(api, world.customer, world.restaurant).json()
    r = signed_post(api, event(order), t=int(time.time()) - 3600)
    assert r.status_code == 401 and r.json()["error"]["code"] == "TIMESTAMP_OUT_OF_TOLERANCE"
    assert Order.objects.get(pk=order["id"]).payment_status == "UNPAID"


def test_replayed_event_is_applied_once(api, world):
    order = place_order(api, world.customer, world.restaurant).json()
    ev = event(order)
    first = signed_post(api, ev)
    second = signed_post(api, ev)
    assert first.json()["status"] == "processed"
    assert second.status_code == 200 and second.json() == {"status": "duplicate", "processed": False}
    assert WebhookEvent.objects.filter(pk=ev["id"]).count() == 1
    assert Order.objects.get(pk=order["id"]).events.filter(type="PAYMENT_SUCCEEDED").count() == 1


def test_concurrent_duplicate_deliveries(api, world):
    order = place_order(api, world.customer, world.restaurant).json()
    ev = event(order)
    results = run_parallel(lambda: signed_post(Api(), ev), [()] * 10)
    statuses = sorted(r.json()["status"] for r in results)
    assert statuses.count("processed") == 1 and statuses.count("duplicate") == 9
    assert Order.objects.get(pk=order["id"]).events.filter(type="PAYMENT_SUCCEEDED").count() == 1


def test_amount_mismatch_rejected_and_not_recorded(api, world):
    order = place_order(api, world.customer, world.restaurant).json()
    ev = event(order, amount=1.0)
    r = signed_post(api, ev)
    assert r.status_code == 409 and r.json()["error"]["code"] == "AMOUNT_MISMATCH"
    assert not WebhookEvent.objects.filter(pk=ev["id"]).exists()
    assert Order.objects.get(pk=order["id"]).payment_status == "UNPAID"


def test_unknown_order_and_other_event_types(api, world):
    r = signed_post(api, {"id": "e1", "type": "payment.succeeded", "data": {"order_id": str(uuid.uuid4()), "amount": 5}})
    assert r.status_code == 404
    r = signed_post(api, {"id": "e2", "type": "charge.refunded", "data": {}})
    assert r.status_code == 200 and r.json()["status"] == "ignored"
    assert signed_post(api, {"id": "e3"}).status_code == 422  # signed but malformed


def test_payment_after_cancellation_flags_refund(api, world):
    order = place_order(api, world.customer, world.restaurant).json()
    api.post(f"/api/orders/{order['id']}/status", world.customer.token, {"status": "CANCELLED"})
    r = signed_post(api, event(order))
    assert r.json()["status"] == "refund_required"
    assert Order.objects.get(pk=order["id"]).payment_status == "REFUND_REQUIRED"
