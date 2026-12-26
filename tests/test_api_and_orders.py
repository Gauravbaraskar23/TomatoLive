"""M1 (auth/roles/validation/error format) and M2 (state machine, idempotency)."""
import uuid

import pytest

from accounts.models import Role
from orders.models import Order

from .conftest import make_user, place_order, run_parallel

pytestmark = pytest.mark.django_db(transaction=True)


def assert_error(resp, status, code=None):
    assert resp.status_code == status, resp.content
    err = resp.json()["error"]
    assert set(err) == {"code", "message", "details", "request_id"}
    if code:
        assert err["code"] == code
    return err


# ------------------------------------------------------------------ M1
def test_register_login_me(api):
    r = api.post("/api/auth/register", body={"email": "a@b.com", "password": "secret123", "name": "A", "role": "customer"})
    assert r.status_code == 201 and r.json()["access_token"]
    assert_error(api.post("/api/auth/register", body={"email": "a@b.com", "password": "secret123", "name": "A", "role": "customer"}), 409, "EMAIL_TAKEN")
    login = api.post("/api/auth/login", body={"email": "a@b.com", "password": "secret123"})
    assert login.status_code == 200
    me = api.get("/api/auth/me", login.json()["access_token"])
    assert me.json()["email"] == "a@b.com"
    assert_error(api.post("/api/auth/login", body={"email": "a@b.com", "password": "wrong"}), 401, "INVALID_CREDENTIALS")


def test_cannot_self_register_as_admin(api):
    assert_error(api.post("/api/auth/register", body={"email": "x@y.com", "password": "secret123", "name": "X", "role": "admin"}), 422, "VALIDATION_ERROR")


def test_unauthenticated_and_bad_token(api, world):
    assert_error(api.post("/api/orders", body={}), 401, "UNAUTHENTICATED")
    assert_error(api.get("/api/orders/" + str(uuid.uuid4()), "garbage"), 401, "INVALID_TOKEN")


def test_role_enforcement(api, world):
    rider = make_user(Role.RIDER)
    r = api.post("/api/orders", rider.token, {"restaurant_id": world.restaurant.id, "total": 10}, **{"Idempotency-Key": "k"})
    assert_error(r, 403, "FORBIDDEN")
    assert_error(api.get("/api/admin/metrics", world.customer.token), 403)
    assert api.get("/api/admin/metrics", world.admin.token).status_code == 200


def test_validation_errors_are_uniform(api, world):
    h = {"Idempotency-Key": "k1"}
    err = assert_error(api.post("/api/orders", world.customer.token, {"restaurant_id": "nope", "items": []}, **h), 422, "VALIDATION_ERROR")
    assert "restaurant_id" in err["details"]
    assert_error(api.post("/api/orders", world.customer.token, {"restaurant_id": world.restaurant.id,
                 "items": [{"name": "x", "quantity": 0, "price": 5}]}, **h), 422)
    assert_error(api.post("/api/orders", world.customer.token, {"restaurant_id": world.restaurant.id,
                 "items": [{"name": "x", "quantity": 1, "price": 5}]}), 400, "MISSING_IDEMPOTENCY_KEY")
    assert_error(api.post("/api/orders", world.customer.token, {"restaurant_id": str(uuid.uuid4()), "total": 5}, **h), 422)
    assert_error(api.get("/api/orders/" + str(uuid.uuid4()), world.customer.token), 404, "ORDER_NOT_FOUND")
    assert_error(api.get("/api/nope"), 404, "NOT_FOUND")


def test_malformed_json(api, world):
    resp = api.c.post("/api/orders", data="{bad", content_type="application/json",
                      HTTP_AUTHORIZATION=f"Bearer {world.customer.token}", HTTP_IDEMPOTENCY_KEY="k")
    assert_error(resp, 400, "INVALID_JSON")


def test_openapi_docs_served(api):
    assert api.get("/docs").status_code == 200
    schema = api.get("/api/schema")
    assert schema.status_code == 200
    assert b"/api/orders/{order_id}/status" in schema.content


# ------------------------------------------------------------------ M2: order creation
def test_order_json_has_id_status_total(api, world):
    r = place_order(api, world.customer, world.restaurant)
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "PLACED" and body["total"] == 300.0 and uuid.UUID(body["id"])
    assert body["payment_status"] == "UNPAID"


def test_lenient_input_shapes(api, world):
    h = {"Idempotency-Key": uuid.uuid4().hex}
    r = api.post("/api/orders", world.customer.token, {"restaurant_id": world.restaurant.id, "total": 499.5,
                 "delivery_lat": 22.7, "delivery_lng": 75.8}, **h)
    assert r.status_code == 201 and r.json()["total"] == 499.5
    r = api.post("/api/orders", world.customer.token, {"restaurant_id": world.restaurant.id,
                 "items": [{"name": "a", "qty": 3, "unit_price": 10}], "delivery": {"latitude": 22.7, "longitude": 75.8}},
                 **{"Idempotency-Key": uuid.uuid4().hex})
    assert r.status_code == 201 and r.json()["total"] == 30.0


def test_idempotent_create(api, world):
    a = place_order(api, world.customer, world.restaurant, key="same")
    b = place_order(api, world.customer, world.restaurant, key="same")
    assert a.status_code == b.status_code == 201
    assert a.json()["id"] == b.json()["id"] and b["Idempotent-Replayed"] == "true"
    assert Order.objects.count() == 1
    # same key, different body -> refused, not silently merged
    c = api.post("/api/orders", world.customer.token, {"restaurant_id": world.restaurant.id, "total": 1}, **{"Idempotency-Key": "same"})
    assert_error(c, 409, "IDEMPOTENCY_KEY_REUSED")
    # keys are per customer
    other = make_user(Role.CUSTOMER)
    d = place_order(api, other, world.restaurant, key="same")
    assert d.json()["id"] != a.json()["id"]


def test_concurrent_identical_requests_create_one_order(api, world):
    from .conftest import Api  # APIClient is not thread-safe: give each thread its own

    def go2(_):
        return place_order(Api(), world.customer, world.restaurant, key="race-key")

    results = run_parallel(go2, [(i,) for i in range(12)])
    assert {r.status_code for r in results} == {201}
    assert len({r.json()["id"] for r in results}) == 1
    assert Order.objects.count() == 1


# ------------------------------------------------------------------ M2: state machine
def _post_status(api, who, oid, status):
    return api.post(f"/api/orders/{oid}/status", who.token, {"status": status})


def _pay(api, world, oid):
    assert api.post(f"/api/payments/mock/charge/{oid}", world.customer.token).status_code == 200


def test_accept_requires_payment(api, world):
    oid = place_order(api, world.customer, world.restaurant).json()["id"]
    assert_error(_post_status(api, world.restaurant, oid, "ACCEPTED"), 409, "PAYMENT_REQUIRED")
    _pay(api, world, oid)
    r = _post_status(api, world.restaurant, oid, "ACCEPTED")
    assert r.status_code == 200 and r.json()["status"] == "ACCEPTED"


def test_illegal_transitions_rejected(api, world):
    oid = place_order(api, world.customer, world.restaurant).json()["id"]
    _pay(api, world, oid)
    for bad in ("READY", "PICKED_UP", "DELIVERED", "PLACED"):
        who = world.admin
        err = assert_error(_post_status(api, who, oid, bad), 409, "ILLEGAL_TRANSITION")
        assert err["details"]["from"] == "PLACED"
    assert_error(_post_status(api, world.restaurant, oid, "BOGUS"), 422, "VALIDATION_ERROR")
    _post_status(api, world.restaurant, oid, "ACCEPTED")
    assert_error(_post_status(api, world.restaurant, oid, "ACCEPTED"), 409, "ILLEGAL_TRANSITION")  # no repeats
    assert api.get(f"/api/orders/{oid}", world.customer.token).json()["status"] == "ACCEPTED"


def test_status_authorization(api, world):
    oid = place_order(api, world.customer, world.restaurant).json()["id"]
    _pay(api, world, oid)
    assert_error(_post_status(api, world.customer, oid, "ACCEPTED"), 403, "FORBIDDEN")
    stranger = make_user(Role.RESTAURANT)
    assert_error(_post_status(api, stranger, oid, "ACCEPTED"), 404, "ORDER_NOT_FOUND")
    other_customer = make_user(Role.CUSTOMER)
    assert_error(api.get(f"/api/orders/{oid}", other_customer.token), 404)
    assert_error(_post_status(api, other_customer, oid, "CANCELLED"), 404)


def test_cancellation_rules(api, world):
    # customer may cancel PLACED and ACCEPTED, not READY
    o1 = place_order(api, world.customer, world.restaurant).json()["id"]
    assert _post_status(api, world.customer, o1, "CANCELLED").json()["status"] == "CANCELLED"
    assert_error(_post_status(api, world.restaurant, o1, "ACCEPTED"), 409, "ILLEGAL_TRANSITION")  # terminal

    o2 = place_order(api, world.customer, world.restaurant).json()["id"]
    _pay(api, world, o2)
    _post_status(api, world.restaurant, o2, "ACCEPTED")
    assert _post_status(api, world.customer, o2, "CANCELLED").status_code == 200

    o3 = place_order(api, world.customer, world.restaurant).json()["id"]
    _pay(api, world, o3)
    _post_status(api, world.restaurant, o3, "ACCEPTED")
    _post_status(api, world.restaurant, o3, "READY")
    assert_error(_post_status(api, world.customer, o3, "CANCELLED"), 409, "CANCELLATION_NOT_ALLOWED")
    assert _post_status(api, world.restaurant, o3, "CANCELLED").status_code == 200  # restaurant may, before pickup
    got = api.get(f"/api/orders/{o3}", world.customer.token).json()
    assert got["cancelled_by"] == "restaurant"


def test_timeline_in_order_detail(api, world):
    oid = place_order(api, world.customer, world.restaurant).json()["id"]
    _pay(api, world, oid)
    _post_status(api, world.restaurant, oid, "ACCEPTED")
    types = [e["type"] for e in api.get(f"/api/orders/{oid}", world.customer.token).json()["timeline"]]
    assert types == ["PLACED", "PAYMENT_SUCCEEDED", "ACCEPTED"]


def test_concurrent_cancel_and_accept_never_both_win(api, world):
    from .conftest import Api

    for _ in range(5):
        oid = place_order(Api(), world.customer, world.restaurant).json()["id"]
        _pay(api, world, oid)
        results = run_parallel(lambda who, st: _post_status(Api(), who, oid, st),
                               [(world.restaurant, "ACCEPTED"), (world.customer, "CANCELLED")])
        final = Order.objects.get(pk=oid).status
        codes = sorted(r.status_code for r in results)
        # accept->cancel both succeed in sequence (customer may cancel ACCEPTED), or cancel wins and accept is 409
        assert final == "CANCELLED"
        assert codes in ([200, 200], [200, 409])
