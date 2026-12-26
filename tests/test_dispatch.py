"""M4 + G1: dispatch correctness, including races. These run against real Postgres + Redis."""
from datetime import timedelta

import pytest
from django.db.models import Count
from django.utils import timezone

from accounts.models import RiderProfile, Role
from dispatch import services
from dispatch.models import LIVE, Offer, OfferStatus
from locations import store
from orders.models import Order

from .conftest import Api, make_ready_order, make_rider_at, make_user, place_order, run_parallel

pytestmark = pytest.mark.django_db(transaction=True)


def live_offers(order_id=None):
    qs = Offer.objects.filter(status__in=LIVE)
    return qs.filter(order_id=order_id) if order_id else qs


def assert_invariants():
    """The three promises, checked against the database after every scenario."""
    # 1. never two live offers (=> never two riders) for one order
    dup = live_offers().values("order_id").annotate(n=Count("id")).filter(n__gt=1)
    assert not dup.exists(), "order with >1 live offer"
    # 2. an assigned order has exactly one rider, and it matches its accepted offer
    # (a CANCELLED order keeps its rider_id as history, but all its offers are released)
    for o in Order.objects.filter(rider__isnull=False).exclude(status="CANCELLED"):
        acc = Offer.objects.filter(order=o, status__in=[OfferStatus.ACCEPTED, OfferStatus.COMPLETED])
        assert acc.count() == 1 and acc.first().rider_id == o.rider_id
    # 3. rider.load == live offers held, and never above capacity
    for p in RiderProfile.objects.all():
        held = live_offers().filter(rider_id=p.pk).count()
        assert p.load == held <= p.capacity, f"rider {p.pk}: load={p.load} held={held} cap={p.capacity}"


def ready_order_row(world):
    from orders.models import OrderStatus

    return Order.objects.create(customer_id=world.customer.id, restaurant_id=world.restaurant.id, total=100,
                                items=[], delivery_lat=22.72, delivery_lng=75.86, status=OrderStatus.READY,
                                payment_status="PAID", ready_at=timezone.now(), accepted_at=timezone.now())


# ------------------------------------------------------------------ basics
def test_offer_goes_to_nearest_free_rider(api, world):
    far = make_rider_at(north_m=3000)
    near = make_rider_at(north_m=200)
    mid = make_rider_at(east_m=1200)
    oid = make_ready_order(api, world.customer, world.restaurant)  # dispatch ran async-eagerly on READY
    offer = Offer.objects.get(order_id=oid, status=OfferStatus.PENDING)
    assert str(offer.rider_id) == near.id
    # rider sees it through the contract endpoint
    got = api.get(f"/api/riders/{near.id}/offers", near.token).json()["offers"]
    assert [(o["offer_id"], o["order_id"]) for o in got] == [(str(offer.id), oid)]
    assert api.get(f"/api/riders/{mid.id}/offers", mid.token).json() == {"offers": []}
    assert_invariants()


def test_riders_cannot_see_or_accept_each_others_offers(api, world):
    a, b = make_rider_at(north_m=100), make_rider_at(north_m=500)
    oid = make_ready_order(api, world.customer, world.restaurant)
    offer = Offer.objects.get(order_id=oid)
    assert api.get(f"/api/riders/{a.id}/offers", b.token).status_code == 403
    r = api.post(f"/api/riders/{b.id}/offers/{offer.id}/accept", b.token)
    assert r.status_code == 404 and r.json()["error"]["code"] == "OFFER_NOT_FOUND"


def test_full_delivery_flow_releases_capacity(api, world):
    rider = make_rider_at(north_m=300, capacity=1)
    oid = make_ready_order(api, world.customer, world.restaurant)
    offer = Offer.objects.get(order_id=oid)
    acc = api.post(f"/api/riders/{rider.id}/offers/{offer.id}/accept", rider.token)
    assert acc.status_code == 200 and acc.json()["order"]["rider_id"] == rider.id
    # idempotent retry
    assert api.post(f"/api/riders/{rider.id}/offers/{offer.id}/accept", rider.token).status_code == 200
    assert RiderProfile.objects.get(pk=rider.id).load == 1
    # capacity 1 and full: a second order must NOT be offered to this rider
    oid2 = make_ready_order(api, world.customer, world.restaurant)
    assert not Offer.objects.filter(order_id=oid2).exists()
    # pickup / deliver (only the assigned rider may)
    other = make_rider_at()
    assert api.post(f"/api/orders/{oid}/status", other.token, {"status": "PICKED_UP"}).status_code == 403
    assert api.post(f"/api/orders/{oid}/status", rider.token, {"status": "PICKED_UP"}).status_code == 200
    assert api.post(f"/api/orders/{oid}/status", rider.token, {"status": "DELIVERED"}).status_code == 200
    assert RiderProfile.objects.get(pk=rider.id).load == 0  # slot freed
    services.sweep()  # the waiting order is now offered to a free rider (nearest: `other`, who is at the restaurant)
    assert Offer.objects.filter(order_id=oid2, status=OfferStatus.PENDING).count() == 1
    assert_invariants()


def test_cannot_pick_up_before_assignment(api, world):
    make_rider_at()
    oid = make_ready_order(api, world.customer, world.restaurant)
    r = api.post(f"/api/orders/{oid}/status", world.admin.token, {"status": "PICKED_UP"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_RIDER_ASSIGNED"


# ------------------------------------------------------------------ timeout behaviour
def test_expired_offer_moves_to_next_rider(api, world):
    first, second = make_rider_at(north_m=100), make_rider_at(north_m=900)
    oid = make_ready_order(api, world.customer, world.restaurant)
    o1 = Offer.objects.get(order_id=oid, status=OfferStatus.PENDING)
    assert str(o1.rider_id) == first.id
    Offer.objects.filter(pk=o1.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert services.expire_offer(str(o1.id)) == "expired"  # what the 30 s timer task does
    o1.refresh_from_db()
    assert o1.status == OfferStatus.EXPIRED
    o2 = Offer.objects.get(order_id=oid, status=OfferStatus.PENDING)
    assert str(o2.rider_id) == second.id
    assert RiderProfile.objects.get(pk=first.id).load == 0
    assert_invariants()


def test_accept_after_timeout_is_rejected_even_if_timer_never_ran(api, world):
    first, second = make_rider_at(north_m=100), make_rider_at(north_m=900)
    oid = make_ready_order(api, world.customer, world.restaurant)
    o1 = Offer.objects.get(order_id=oid, status=OfferStatus.PENDING)
    Offer.objects.filter(pk=o1.pk).update(expires_at=timezone.now() - timedelta(seconds=2))  # timer job lost / late
    r = api.post(f"/api/riders/{first.id}/offers/{o1.id}/accept", first.token)
    assert r.status_code == 409 and r.json()["error"]["code"] == "OFFER_EXPIRED"
    assert Order.objects.get(pk=oid).rider_id is None
    assert RiderProfile.objects.get(pk=first.id).load == 0
    # the late accept itself triggered the hand-off to the next rider
    o2 = Offer.objects.get(order_id=oid, status=OfferStatus.PENDING)
    assert str(o2.rider_id) == second.id
    # and the late rider cannot sneak in afterwards either
    again = api.post(f"/api/riders/{first.id}/offers/{o1.id}/accept", first.token)
    assert again.status_code == 409 and again.json()["error"]["code"] == "OFFER_EXPIRED"
    assert api.post(f"/api/riders/{second.id}/offers/{o2.id}/accept", second.token).status_code == 200
    assert_invariants()


def test_expire_timer_does_nothing_if_rider_already_accepted(api, world):
    rider = make_rider_at()
    oid = make_ready_order(api, world.customer, world.restaurant)
    offer = Offer.objects.get(order_id=oid)
    api.post(f"/api/riders/{rider.id}/offers/{offer.id}/accept", rider.token)
    Offer.objects.filter(pk=offer.pk).update(expires_at=timezone.now() - timedelta(seconds=5))
    assert services.expire_offer(str(offer.id)) == "noop"
    assert Order.objects.get(pk=oid).rider_id is not None
    assert_invariants()


def test_decline_goes_to_next_rider(api, world):
    a, b = make_rider_at(north_m=100), make_rider_at(north_m=600)
    oid = make_ready_order(api, world.customer, world.restaurant)
    o1 = Offer.objects.get(order_id=oid, status=OfferStatus.PENDING)
    assert api.post(f"/api/riders/{a.id}/offers/{o1.id}/reject", a.token).status_code == 200
    assert str(Offer.objects.get(order_id=oid, status=OfferStatus.PENDING).rider_id) == b.id
    assert_invariants()


def test_sweeper_recovers_when_no_rider_was_online(api, world):
    oid = make_ready_order(api, world.customer, world.restaurant)  # nobody online yet
    assert not Offer.objects.filter(order_id=oid).exists()
    rider = make_rider_at(north_m=400)
    stats = services.sweep()
    assert stats["queued"] >= 1
    assert Offer.objects.get(order_id=oid).rider_id == rider.user.id


def test_offline_rider_is_never_offered(api, world):
    silent = make_rider_at(north_m=50)
    live = make_rider_at(north_m=2500)
    store.sweep_offline(now=__import__("time").time() + 61)  # silent rider: no ping for >60s
    store.record_ping(live.id, *__import__("tests.conftest", fromlist=["offset"]).offset(22.7196, 75.8577, 2500, 0))  # live pings again
    oid = make_ready_order(api, world.customer, world.restaurant)
    assert str(Offer.objects.get(order_id=oid).rider_id) == live.id


def test_cancel_releases_offer_and_slot(api, world):
    rider = make_rider_at()
    oid = make_ready_order(api, world.customer, world.restaurant)
    assert RiderProfile.objects.get(pk=rider.id).load == 1
    assert api.post(f"/api/orders/{oid}/status", world.restaurant.token, {"status": "CANCELLED"}).status_code == 200
    assert RiderProfile.objects.get(pk=rider.id).load == 0
    assert not live_offers().exists()
    offer = Offer.objects.get(order_id=oid)
    r = api.post(f"/api/riders/{rider.id}/offers/{offer.id}/accept", rider.token)
    assert r.status_code == 409 and r.json()["error"]["code"] == "OFFER_NOT_PENDING"


def test_batching_prefers_rider_already_visiting_same_restaurant(api, world):
    a = make_rider_at(north_m=1100)          # farther, but about to collect from this restaurant
    b = make_rider_at(north_m=300)           # nearer and completely free
    o1 = ready_order_row(world)
    assert services._try_offer(o1.id, a.id, 1100)
    o2 = ready_order_row(world)
    assert services.dispatch_order(o2.id) == "offered"
    assert str(Offer.objects.get(order=o2, status=OfferStatus.PENDING).rider_id) == a.id
    assert_invariants()


# ------------------------------------------------------------------ the races
def test_race_many_dispatchers_one_order_one_rider(world):
    """16 workers try to give ONE order to 16 different riders at the same instant."""
    riders = [make_rider_at(north_m=100 * i) for i in range(16)]
    order = ready_order_row(world)
    results = run_parallel(services._try_offer, [(order.id, r.id, 100 * i) for i, r in enumerate(riders)])
    assert sum(1 for x in results if x) == 1
    assert live_offers(order.id).count() == 1
    assert sum(p.load for p in RiderProfile.objects.all()) == 1  # losers' slots were rolled back
    assert_invariants()


def test_race_same_order_dispatched_by_many_workers(world):
    for i in range(8):
        make_rider_at(north_m=150 * i)
    order = ready_order_row(world)
    run_parallel(services.dispatch_order, [(order.id,)] * 20)
    assert live_offers(order.id).count() == 1
    assert_invariants()


def test_race_capacity_never_exceeded(world):
    """30 orders, 5 riders with capacity 2 (10 slots), dispatched by 12 threads, several rounds."""
    riders = [make_rider_at(north_m=200 * i, capacity=2) for i in range(5)]
    orders = [ready_order_row(world) for _ in range(30)]
    for _ in range(3):
        run_parallel(services.dispatch_order, [(o.id,) for o in orders] * 2, workers=12)
        assert_invariants()
    assert live_offers().count() == 10  # exactly the free slots, no more, no less
    for r in riders:
        assert RiderProfile.objects.get(pk=r.id).load == 2


def test_race_riders_accepting_while_dispatch_continues(api, world):
    riders = [make_rider_at(north_m=150 * i, capacity=2) for i in range(6)]
    orders = [ready_order_row(world) for _ in range(20)]
    run_parallel(services.dispatch_order, [(o.id,) for o in orders], workers=10)

    def accept(rider_id, offer_id):
        try:
            return services.accept_offer(rider_id, offer_id)
        except Exception as e:  # Conflict is a legal outcome of a race
            return e

    pending = list(Offer.objects.filter(status=OfferStatus.PENDING).values_list("rider_id", "id"))
    # every accept twice, interleaved with more dispatching
    jobs = [("a", r, o) for r, o in pending] * 2
    run_parallel(lambda kind, r, o: accept(r, o) if kind == "a" else services.dispatch_order(o), jobs + [("d", None, o.id) for o in orders], workers=12)
    assert_invariants()
    assigned = Order.objects.filter(rider__isnull=False)
    assert assigned.count() == len(pending)
    assert len({o.rider_id for o in assigned}) <= len(riders)


def test_race_accept_vs_restaurant_cancel(api, world):
    for _ in range(6):
        rider = make_rider_at()
        o = ready_order_row(world)
        offer = services._try_offer(o.id, rider.id, 10)
        assert offer

        def accept():
            try:
                return services.accept_offer(rider.id, offer.id)
            except Exception as e:
                return e

        def cancel():
            return Api().post(f"/api/orders/{o.id}/status", world.restaurant.token, {"status": "CANCELLED"})

        run_parallel(lambda f: f(), [(accept,), (cancel,)])
        final = Order.objects.get(pk=o.id)
        assert final.status == "CANCELLED"  # restaurant may cancel READY orders either way round
        assert not live_offers(o.id).exists()
        assert RiderProfile.objects.get(pk=rider.id).load == 0
        assert_invariants()
