"""Dispatch: offering READY orders to the nearest free rider, safely under concurrency.

HOW DOUBLE ASSIGNMENT IS PREVENTED  (three independent layers)
  1. Row lock: every change to an order's assignment first does SELECT ... FOR UPDATE on the
     order row, so two dispatchers / an accept / a cancel for the same order run one at a time.
  2. Partial UNIQUE index `uniq_live_offer_per_order`: even if the code were wrong, Postgres
     refuses a second live (PENDING/ACCEPTED) offer for the same order.
  3. Compare-and-set UPDATEs: `UPDATE order SET rider=? WHERE id=? AND rider IS NULL AND
     status='READY'` and `UPDATE rider SET load=load+1 WHERE id=? AND load < capacity`. The
     database decides the winner atomically; the loser sees 0 rows updated.

HOW CAPACITY IS ENFORCED
  A rider "slot" is reserved when an offer is created and released when it ends, so
  rider.load == number of live offers. A rider can therefore never be holding (or be offered)
  more than `capacity` orders, even if 100 workers dispatch at the same moment.

LOCK ORDER (to avoid deadlocks): order row -> offer row -> rider row. Always.
"""
import logging
import math
import time
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Sum
from django.utils import timezone

from accounts.models import RiderProfile
from common.errors import Conflict, NotFound
from common.redis import get_redis
from locations import store
from orders.models import Order, OrderEvent, OrderStatus
from tracking import service as tracking

from .models import LIVE, Offer, OfferStatus

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- helpers
def _event(order_id, type_, **meta):
    OrderEvent.objects.create(order_id=order_id, type=type_, actor_role="system", meta=meta)


def _enqueue_dispatch(order_id):
    from .tasks import dispatch_order_task

    transaction.on_commit(lambda: dispatch_order_task.delay(str(order_id)))


def _schedule_expiry(offer_id, delay):
    from .tasks import expire_offer_task

    if settings.CELERY_TASK_ALWAYS_EAGER:
        return  # eager mode ignores countdowns; tests call expire_offer() themselves
    transaction.on_commit(lambda: expire_offer_task.apply_async(args=[str(offer_id)], countdown=delay))


def release_offer(offer, to_status, from_statuses):
    """Atomically move an offer out of `from_statuses` and free the rider's slot.
    Returns True only for the caller that actually performed the transition."""
    updated = Offer.objects.filter(pk=offer.pk, status__in=from_statuses).update(
        status=to_status, responded_at=timezone.now()
    )
    if updated:
        RiderProfile.objects.filter(pk=offer.rider_id, load__gt=0).update(load=F("load") - 1)
    return bool(updated)


def release_live_offers(order_id, to_status):
    """Used on cancellation / delivery: end every live offer of an order. Caller holds the order lock."""
    released = []
    for offer in Offer.objects.filter(order_id=order_id, status__in=LIVE):
        if release_offer(offer, to_status, LIVE):
            released.append(offer)
            rider_id, oid = offer.rider_id, str(order_id)
            transaction.on_commit(lambda r=rider_id, o=oid: store.remove_rider_order(r, o))
    return released


# --------------------------------------------------------------------------- surge
def surge_state():
    """Demand vs supply right now: READY orders nobody holds vs free slots on online riders."""
    pending = Order.objects.filter(status=OrderStatus.READY, rider__isnull=True).count()
    online = store.online_rider_ids()
    free = 0
    if online:
        agg = RiderProfile.objects.filter(pk__in=online).aggregate(s=Sum(F("capacity") - F("load")))
        free = agg["s"] or 0
    ratio = pending / free if free else (float(pending) if pending else 0.0)
    return {"pending_orders": pending, "online_riders": len(online), "free_slots": free,
            "ratio": round(ratio, 2), "surge": pending > free}


def _search_radius_km(order, surge):
    """Grow the radius the longer an order waits (+1 km/min). Under surge keep trips short
    (no growth) so scarce riders are not sent far away."""
    base = settings.DISPATCH_RADIUS_KM
    if surge:
        return base
    waited_min = max(0.0, (timezone.now() - (order.ready_at or order.created_at)).total_seconds() / 60)
    return min(settings.DISPATCH_MAX_RADIUS_KM, base + waited_min)


# --------------------------------------------------------------------------- dispatch
def _try_offer(order_id, rider_id, distance_m):
    """Try to give `order_id` to `rider_id`. Returns the Offer or None. Never raises on a lost race."""
    ttl = settings.OFFER_TTL_SECONDS
    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order_id)  # layer 1
            if order.status != OrderStatus.READY or order.rider_id:
                return None
            if Offer.objects.filter(order_id=order_id, status__in=LIVE).exists():
                return None  # someone else already holds a live offer
            reserved = RiderProfile.objects.filter(pk=rider_id, load__lt=F("capacity")).update(
                load=F("load") + 1  # layer 3: atomic slot reservation
            )
            if not reserved:
                return None  # rider is full
            offer = Offer.objects.create(  # layer 2: unique index backs this up
                order_id=order_id, rider_id=rider_id, distance_m=int(distance_m),
                expires_at=timezone.now() + timedelta(seconds=ttl),
            )
            _event(order_id, "OFFER_SENT", rider_id=str(rider_id), offer_id=str(offer.id), distance_m=int(distance_m))
            _schedule_expiry(offer.id, ttl)
            return offer
    except IntegrityError:
        return None  # lost the race at the DB level; the transaction (incl. slot) was rolled back


def dispatch_order(order_id):
    """Find the best free rider for one READY order and send them an offer.
    Returns a short outcome string (handy for logs and tests)."""
    order = Order.objects.select_related("restaurant").filter(pk=order_id).first()
    if not order or order.status != OrderStatus.READY or order.rider_id:
        return "skipped"
    if Offer.objects.filter(order=order, status=OfferStatus.PENDING).exists():
        return "offer_pending"

    # A short Redis lock avoids N workers doing the same search. It is an optimisation only:
    # correctness comes from the database layers above.
    r = get_redis()
    lock_key = f"lock:dispatch:{order_id}"
    if not r.set(lock_key, "1", nx=True, ex=10):
        return "locked"
    try:
        surge = surge_state()["surge"]
        radius = _search_radius_km(order, surge)
        cands = store.nearby(order.restaurant.lat, order.restaurant.lng, radius, settings.DISPATCH_CANDIDATES)
        if not cands:
            return "no_rider"

        # Don't re-offer to riders who recently ignored/declined this order.
        cutoff = timezone.now() - timedelta(seconds=settings.OFFER_RETRY_COOLDOWN_SECONDS)
        recent = set(
            str(x) for x in Offer.objects.filter(order=order, created_at__gte=cutoff).values_list("rider_id", flat=True)
        )
        cands = [(rid, d) for rid, d in cands if rid not in recent]
        if not cands:
            return "no_rider"

        ids = [rid for rid, _ in cands]
        free = {str(p) for p in RiderProfile.objects.filter(pk__in=ids, load__lt=F("capacity")).values_list("pk", flat=True)}
        cands = [(rid, d) for rid, d in cands if rid in free]

        # Batching (bonus): a rider who is already going to THIS restaurant for another order
        # gets a distance discount, so two orders from one kitchen tend to ride together.
        batching = {
            str(x) for x in Offer.objects.filter(
                rider_id__in=[rid for rid, _ in cands], status__in=LIVE,
                order__restaurant_id=order.restaurant_id, order__status=OrderStatus.READY,
            ).values_list("rider_id", flat=True)
        }
        scored = sorted(cands, key=lambda c: c[1] - (settings.BATCH_BONUS_M if c[0] in batching else 0))

        for rid, dist in scored:
            offer = _try_offer(order.id, rid, dist)
            if offer:
                return "offered"
            # Order already taken/changed by someone else? Stop wasting effort.
            fresh = Order.objects.filter(pk=order.id).values("status", "rider_id").first()
            if not fresh or fresh["status"] != OrderStatus.READY or fresh["rider_id"]:
                return "skipped"
            if Offer.objects.filter(order=order, status__in=LIVE).exists():
                return "offer_pending"
        return "no_rider"
    finally:
        r.delete(lock_key)


# --------------------------------------------------------------------------- rider responses
def accept_offer(rider_id, offer_id):
    """Rider says yes. Returns the Offer. Raises Conflict (409) for late/lost offers.

    WHAT IF A RIDER ACCEPTS AFTER THE TIMEOUT?  We never trust the timer: the accept itself
    compares `expires_at` with the server clock under the order lock. If it is late, the offer
    is expired right here (slot released, next rider dispatched) and the rider gets
    409 OFFER_EXPIRED. It does not matter whether the expiry job has run yet.
    """
    offer = Offer.objects.filter(pk=offer_id, rider_id=rider_id).first()
    if not offer:
        raise NotFound("Offer not found", code="OFFER_NOT_FOUND")

    outcome = None
    with transaction.atomic():
        order = Order.objects.select_for_update().select_related("restaurant").get(pk=offer.order_id)  # order lock first
        offer = Offer.objects.select_for_update().get(pk=offer_id)

        if offer.status == OfferStatus.ACCEPTED:
            return offer  # idempotent retry by the same rider
        if offer.status == OfferStatus.PENDING and offer.expires_at <= timezone.now():
            if release_offer(offer, OfferStatus.EXPIRED, [OfferStatus.PENDING]):
                _event(order.id, "OFFER_EXPIRED", rider_id=str(rider_id), offer_id=str(offer.id), late_accept=True)
                _enqueue_dispatch(order.id)  # move on to the next rider
            outcome = ("OFFER_EXPIRED", "The 30 second window to accept this offer has passed")
        elif offer.status != OfferStatus.PENDING:
            code = "OFFER_EXPIRED" if offer.status == OfferStatus.EXPIRED else "OFFER_NOT_PENDING"
            outcome = (code, f"Offer is {offer.status}")
        elif order.status != OrderStatus.READY or order.rider_id:
            release_offer(offer, OfferStatus.CANCELLED, [OfferStatus.PENDING])
            outcome = ("ORDER_NOT_AVAILABLE", f"Order is no longer available (status {order.status})")
        else:
            # Compare-and-set: only one rider can ever flip rider NULL -> X.
            won = Order.objects.filter(pk=order.id, status=OrderStatus.READY, rider__isnull=True).update(
                rider_id=rider_id, updated_at=timezone.now()
            )
            if not won:
                release_offer(offer, OfferStatus.CANCELLED, [OfferStatus.PENDING])
                outcome = ("ORDER_NOT_AVAILABLE", "Order was assigned to someone else")
            else:
                Offer.objects.filter(pk=offer.pk).update(status=OfferStatus.ACCEPTED, responded_at=timezone.now())
                offer.status = OfferStatus.ACCEPTED
                _event(order.id, "RIDER_ASSIGNED", rider_id=str(rider_id), offer_id=str(offer.id))
                order.rider_id = rider_id
                oid = str(order.id)

                def _after():
                    store.add_rider_order(rider_id, oid)
                    tracking.sync_meta(order, rider_id=rider_id)
                    tracking.publish(oid, "assignment", {"order_id": oid, "rider_id": str(rider_id), "status": order.status})

                transaction.on_commit(_after)
    if outcome:
        raise Conflict(outcome[1], code=outcome[0])
    return offer


def decline_offer(rider_id, offer_id):
    offer = Offer.objects.filter(pk=offer_id, rider_id=rider_id).first()
    if not offer:
        raise NotFound("Offer not found", code="OFFER_NOT_FOUND")
    with transaction.atomic():
        if release_offer(offer, OfferStatus.DECLINED, [OfferStatus.PENDING]):
            _event(offer.order_id, "OFFER_DECLINED", rider_id=str(rider_id), offer_id=str(offer.id))
            _enqueue_dispatch(offer.order_id)
            return offer
    offer.refresh_from_db()
    if offer.status == OfferStatus.DECLINED:
        return offer
    raise Conflict(f"Offer is {offer.status}", code="OFFER_NOT_PENDING")


def expire_offer(offer_id):
    """Timer job: 30 s after an offer was sent. No-op if the rider already answered."""
    offer = Offer.objects.filter(pk=offer_id).first()
    if not offer or offer.status != OfferStatus.PENDING:
        return "noop"
    remaining = (offer.expires_at - timezone.now()).total_seconds()
    if remaining > 0:  # fired a hair early: try again when it is really due
        from .tasks import expire_offer_task

        if settings.CELERY_TASK_ALWAYS_EAGER:
            return "early"

        expire_offer_task.apply_async(args=[str(offer_id)], countdown=math.ceil(remaining))
        return "rescheduled"
    with transaction.atomic():
        if release_offer(offer, OfferStatus.EXPIRED, [OfferStatus.PENDING]):  # CAS: PENDING only
            _event(offer.order_id, "OFFER_EXPIRED", rider_id=str(offer.rider_id), offer_id=str(offer.id))
            _enqueue_dispatch(offer.order_id)
            return "expired"
    return "noop"


# --------------------------------------------------------------------------- periodic sweep
def sweep():
    """Runs every few seconds (Celery beat). Makes the system self-healing:
       1. expire offers whose timer job was lost,
       2. mark riders silent for 60 s offline (and tell customers waiting on them),
       3. (re)queue dispatch for READY orders that nobody holds and nobody is offered to."""
    stats = {"expired": 0, "offline": 0, "queued": 0}
    now = timezone.now()
    for offer_id in Offer.objects.filter(status=OfferStatus.PENDING, expires_at__lte=now).values_list("id", flat=True)[:500]:
        if expire_offer(str(offer_id)) == "expired":
            stats["expired"] += 1

    offline = store.sweep_offline()
    stats["offline"] = len(offline)
    r = get_redis()
    for rider_id in offline:
        for oid in r.smembers(store.rider_orders_key(rider_id)):
            tracking.publish(oid, "rider_offline", {"order_id": oid, "rider_id": rider_id,
                                                    "message": "Rider connection lost; waiting for signal"})

    from .tasks import dispatch_order_task

    waiting = (
        Order.objects.filter(status=OrderStatus.READY, rider__isnull=True)
        .exclude(offers__status=OfferStatus.PENDING)  # already has an offer in flight
        .order_by("ready_at")[:300]  # oldest first: fair under surge
        .values_list("id", flat=True)
    )
    for oid in waiting:
        dispatch_order_task.delay(str(oid))
        stats["queued"] += 1
    return stats
