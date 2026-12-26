"""Payment webhook: signature verificataion + idempotent processing.

Signature scheme (Stripe-style):
    header X-Signature: t=<unix seconds>, v1=<hex>
    v1 = HMAC_SHA256(secret, "<t>.<raw request body>")
We verify against the RAW bytes (re-serialising JSON would change them), compare in constant time,
and reject timestamps older/newer than WBHOOK_TOLERANCE_SECONDS, 
so a captured request cannot be replayed later. Replaying it inside the window is harmless:
the event id is the primary key of WebhookEvent, so it is applied once.
"""
import hashlib
import hmac
import json
import time
import uuid 
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from common.errors import APIError, Conflict, NotFound, ValidationFailed
from orders.models import Order, OrderEvent, OrderStatus, PaymentStatus
# from tracking import service as tracking

from .models import WebhookEvent


class InvalidSignature(APIError):
    status_code, code, default_message = 401, "INVALID_SIGNATURE", "Webhook signature verification failed"
    

def sign(raw: bytes, secret=None, t=None):
    secret = secret or settings.PAYMENT_WEBHOOK_SECRET
    t = int(t if t is not None else time.time())
    digest = hmac.new(secret.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    return f"t={t},v1={digest}"


def verify_signature(raw: bytes, header: str, now=None):
    if not header:
        raise InvalidSignature("Missing X-Signature header")
    parts = {}
    for chunk in header.split(","):
        k, _, v = chunk.strip().partition("=")
        parts.setdefault(k, []).append(v)
    try:
        t = int(parts["t"][0])
        candidates = parts["v1"]
    except (KeyError, ValueError):
        raise InvalidSignature("Malformed X-Signature header")
    now = now if now is not None else time.time()
    if abs(now - t) > settings.WEBHOOK_TOLERANCE_SECONDS:
        raise InvalidSignature("Timestamp outside tolerance(possible replay)", code="TIMESTAMP_OUT_OF_TOLERANCE")
    expected = hmac.new(settings.PAYMENT_WEBHOOK_SECRET.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, c) for c in candidates):
        raise InvalidSignature()
    
    
def _money(value):
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise ValidationFailed(details={"data.amount":["Must be a number"]})
    

def handle_raw(raw: bytes, header: str):
    # Verify, parse, process.Returns a dict for the HTTP response.
    verify_signature(raw, header)
    try:
        event = json.loads(raw)
        event_id, etype, data = str(event["id"]), str(event["type"]), event["data"]
        if not isinstance(data, dict):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        raise ValidationFailed("Malformed event body", details={"body": ["Expected {id, type, data}"]})
    return process_event(event_id, etype, data)         


def process_event(event_id, etype, data):
    if etype != "payment.succeeded": 
        return {"status": "ignored", "type": etype}
    try:
        order_id = uuid.UUID(str(data.get("order_id")))
    except ValueError:
        raise ValidationFailed(details={"data.order_id": ["Must be a valid order id"]})
    amount = _money(data.get("amount"))
    
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if not order:
            raise NotFound("Order not found", code="ORDER_NOT_FOUND")
        try:
            with transaction.atomic():
                WebhookEvent.objects.create(id=event_id, type=etype, order_id=order_id, amount=amount)
        except IntegrityError:
            return {"status": "duplicate", "processed": False} # replay of an event we already appplied
        
        # Provider sends major unit; mino units (x100) are tolerated, never an underpayment.
        if amount not in (order.total, order.total * 100):
            raise Conflict(f"Amount {amount} does not match order total {order.total}", code="AMOUNT_MISMATCH")
        # raising rolls back the WebhookEvent row too: a bad event is not "processed"
        
        if order.payment_status == PaymentStatus.PAID:
            return {"status": "already_paid", "processed": False}
        if order.status == OrderStatus.CANCELLED:
            Order.objects.filter(pk=order.pk).update(payment_status=PaymentStatus.REFUND_REQUIRED)
            OrderEvent.objects.create(order=order, type="REFUND_REQUIRED", actor_role="system", meta={"event": event_id})
            return {"status": "refund_required", "processed": True}
        
        Order.objects.filter(pk=order.pk, payment_status=PaymentStatus.UNPAID).update(
            payment_status=PaymentStatus.PAID, paid_at=timezone.now()
        )
        OrderEvent.objects.create(order=order, type="PAYMENT_SUCCEEDED", actor_role="system",
                                 meta={"event": event_id, "amount": str(amount)})
        oid = str(order.id)
        # transaction.on_commit(lambda: tracking.publish(oid, "payment", {"order_id": oid, "payment_status": "PAID"}))
        return {"status": "processed", "processed": True}
    

def mock_provider_charge(order):
    """The 'mock payment provider': builds a payment.succeeded event,
    signs it with the shared secret and delivers it through the exact same code path as a real webhook."""
    body = {"id": f"evt_{uuid.uuid4().hex}", "type": "payment.succeeded",
            "data": {"order_id": str(order.id), "amount": float(order.total)}}
    raw = json.dumps(body, separators=(",", ":")).encode()
    return handle_raw(raw, sign(raw))


        