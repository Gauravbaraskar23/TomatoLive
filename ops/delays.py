"""Delay classification for ops (and for the support bot's "why is it late?").

An order's life is split into stages using its event timeline. Each stage has an expected
maximum duration. The stage that overshoots its budget by the largest ratio is the reason.
Pure logic over data, so it is deterministic and testable (no LLM involved, nothing invented).
"""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from locations import store
from orders.models import OrderStatus

# stage -> (budget seconds, reason code, human text)
STAGES = {
    "awaiting_payment": (300, "PAYMENT_PENDING", "payment was not confirmed quickly"),
    "restaurant_accept": (180, "RESTAURANT_SLOW_TO_ACCEPT", "the restaurant was slow to accept the order"),
    "kitchen": (1200, "KITCHEN_DELAY", "the kitchen took longer than usual to prepare the food"),
    "dispatch": (120, "NO_RIDER_AVAILABLE", "it took a while to find an available rider nearby"),
    "pickup": (480, "RIDER_SLOW_TO_PICKUP", "the rider took long to reach the restaurant"),
    "transit": (1500, "TRANSIT_DELAY", "the delivery trip is taking longer than expected"),
}
REASON_TEXT = {code: text for _, code, text in STAGES.values()}
REASON_TEXT["RIDER_OFFLINE"] = "we lost the rider's GPS signal"
REASON_TEXT["MULTIPLE_MINOR_DELAYS"] = "several small delays added up"


def _first(events, type_):
    for e in events:
        if e.type == type_:
            return e.at
    return None


def _last(events, type_):
    found = None
    for e in events:
        if e.type == type_:
            found = e.at
    return found


def classify_order(order, events=None, now=None):
    now = now or timezone.now()
    events = list(events if events is not None else order.events.all())
    promised_at = order.created_at + timedelta(minutes=settings.PROMISED_DELIVERY_MINUTES)

    t_paid = _first(events, "PAYMENT_SUCCEEDED")
    t_acc = _first(events, OrderStatus.ACCEPTED)
    t_ready = _first(events, OrderStatus.READY)
    t_assigned = _last(events, "RIDER_ASSIGNED")
    t_picked = _first(events, OrderStatus.PICKED_UP)
    t_done = _first(events, OrderStatus.DELIVERED)
    t_cancel = _first(events, OrderStatus.CANCELLED)
    end = t_done or t_cancel or now

    def span(a, b):
        return None if a is None else max(0.0, ((b or end) - a).total_seconds())

    stages = {
        "awaiting_payment": span(order.created_at, t_paid),
        "restaurant_accept": span(t_paid, t_acc) if t_paid else None,
        "kitchen": span(t_acc, t_ready) if t_acc else None,
        "dispatch": span(t_ready, t_assigned) if t_ready else None,
        "pickup": span(t_assigned, t_picked) if t_assigned else None,
        "transit": span(t_picked, t_done) if t_picked else None,
    }
    # A stage that has not started yet is None; a stage still running is measured up to `end` (now).

    terminal = order.status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED)
    if order.status == OrderStatus.CANCELLED:
        is_late, late_by = False, 0
    else:
        finish = t_done or now
        late_by = max(0, int((finish - promised_at).total_seconds()))
        is_late = late_by > 0

    reason = None
    ratios = {k: v / STAGES[k][0] for k, v in stages.items() if v is not None}
    over = {k: r for k, r in ratios.items() if r >= 1}
    if is_late:
        if over:
            worst = max(over, key=over.get)
            reason = STAGES[worst][1]
        else:
            reason = "MULTIPLE_MINOR_DELAYS"
        if order.status == OrderStatus.PICKED_UP and order.rider_id:
            loc = store.get_location(order.rider_id)
            if loc is not None and not loc["online"]:
                reason = "RIDER_OFFLINE"

    expired = sum(1 for e in events if e.type in ("OFFER_EXPIRED", "OFFER_DECLINED"))
    return {
        "order_id": str(order.id),
        "status": order.status,
        "promised_at": promised_at.isoformat(),
        "is_late": is_late,
        "late_by_seconds": late_by,
        "reason": reason,
        "reason_text": REASON_TEXT.get(reason) if reason else None,
        "stage_seconds": {k: (round(v) if v is not None else None) for k, v in stages.items()},
        "evidence": {"offers_expired_or_declined": expired, "finished": terminal},
    }
