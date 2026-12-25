# Order business logic: idempotent creation and the guarded state machine.
import hashlib
import json

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.db.models import F

from accounts.models import RiderProfile, Role, User
from common.errors import Conflict, Forbidden, NotFound, ValidationFailed
# from tracking import service as tracking

from .models import IdempotencyRecord, Order, OrderEvent, OrderStatus
from .state_machine import CANCEL_FROM, ROLE_CAN_TARGET, TERMINAL, TRANSITIONS, is_legal

S = OrderStatus

# create
def _hash_request(data):
    canon = json.dumps(data, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()


def create_order(customer_id, idempotency_key, data):
    """ Create an order exactly once per (customer, Idempotency-Key).
    - same key + same body -> the ORIGINAL order is returned (created=False)
    - same key + other body -> 409 IDEMPOTENCY_KEY_REUSED
    - two identical requests racing -> the UNIQUE(user, key) constraints lets exactly one
        INSERT win; the other catches IntegrityError and return the winner's order.
    """
    restaurant = User.objects.filter(pk=data["restaurant_id"], role=Role.RESTAURANT, is_active=True).first()
    if not restaurant:
        raise ValidationFailed(details={"restaurant_id": ["Unknown restaurant"]})
    customer = User.objects.get(pk=customer_id)
    
    lat, lng = data.get("delivery_lat"), data.get("delivery_lng")
    if lat is None:
        lat, lng = customer.lat, customer.lng
    if lat is None or lng is None:
        raise ValidationFailed(details={"delivery": ["Delivery location is required (none saved on your profile)"]})
    
    req_hash = _hash_request({
        "restaurant_id": str(data["restaurant_id"]),
        "items": data.get("items"), "total": data["total"],
        "lat": lat, "lng": lng, "address": data.get("delivery_address", ""),
    })
    try:
        with transaction.atomic():
            order = Order.objects.create(
                customer= customer, restaurant=restaurant,
                items=[{"name": i["name"], "quantity": i["quantity"], "price": float(i["price"])} for i in data.get("items", [])],
                total=data["total"], delivery_lat=lat, 
                delivery_lng = lng,
                delivery_address = data.get("delivery_address", ""),
                
            )
            IdempotencyRecord.objects.create(user=customer, key=idempotency_key, request_hash=req_hash, order=order)
            OrderEvent.objects.create(order=order, type=S.PLACED, actor_role=Role.CUSTOMER)
        return order, True
    except IntegrityError:
        rec = IdempotencyRecord.objects.select_related("order").filter(user_id=customer_id, key=idempotency_key).first()
        if rec is None:
            raise # a different integrity problem, do not hide it
        if rec.request_hash != req_hash:
            raise Conflict("Idempotency-Key was already used with a different request body", code="IDEMPOTENCY_KEY_REUSED")
        return rec.order, False
    

# # transitions
# def transition(order_id, target, principal, reason=""):
#     """Move an order to `target` if (a) the caller is allowed (403) and (b) the move is legal (409).
#     Runs under a row lock so two concurrent changes (e.g. customer cancels while restaurant marks READY) are serialised;
#     the second one sees the new state and is rejected.
#     """ 
#     from dispatch import services as dispatch
    
#     target = S(target)
#     with transaction.atomic():
#         order = Order.objects.select_for_update().select_related("restaurant").filter(pk=order_id).first()
#         if not order:
#             raise NotFound("Order not found", code="ORDER_NOT_FOUND")
        
#         # nobody can move an order back to PLACED
#         if target == S.PLACED:
#             raise Conflict(f"Cannot move order from {order.status} to {target}", code="ILLEGAL_TRANSITION",
#                                     details={"from": order.status,
#                                     "to": target,
#                                     "allowed": sorted(x.value for x in TRANSITIONS[S(order.status)])})
            
#         # authorization (who are you, and is this your order?)
#         role = principal.role 
#         if role not in ROLE_CAN_TARGET.get(target, set()):
#             raise Forbidden(f"Role '{role}' cannot set status {target}")
        
#         if role == Role.CUSTOMER and str(order.customer_id) != principal.id:
#             raise NotFound("Order not found", code="ORDER_NOT_FOUND")
#         if role == Role.RESTAURANT and str(order.restaurant_id) != principal.id:
#             raise NotFound("Order not found", code="ORDER_NOT_FOUND")
#         if role == Role.RIDER and str(order.rider_id) != principal.id:
#             raise Forbidden("Only the rider assigned to this order can do that", code="NOT_YOUR_ORDER")
        
#         # legality (state machine + cancellation rules + business preconditions)
#         if not is_legal(order.status, target):
#             raise Conflict(f"Cannot move order from {order.status} to {target}", code="ILLEGAL_TRANSITION",
#                            details={"from": order.status, "to": target,
#                                     "allowed": sorted(x.value for x in TRANSITIONS[S(order.status)])})
#         if target == S.CANCELLED and order.status not in CANCEL_FROM[role]:
#             raise Conflict(f"A {role} cannot cancel an order that is {order.status}", code="CANCELLATION_NOT_ALLOWED")
#         if target == S.ACCEPTED and order.payment_status != "PAID":
#             raise Conflict("Order cannot be accepted before payment succeeds", code="PAYMENT_REQUIRED")
#         if target == S.PICKED_UP and not order.rider_id:
#             raise Conflict("No ride has accepted this order yet", code="NO_RIDER_ASSIGNED")
        
#         # apply with compare-and-set on the current status (belt and braces with the lock)
#         now = timezone.now()
#         fields = {"status": target, "updated_at": now}
#         stamp = {S.ACCEPTED: "accepted_at", S.READY: "ready_at", S.PICKED_UP: "picked_up_at", S.DELIVERED: "delivered_at"}
#         if target in stamp:
#             fields[stamp[target]] = now
#         if target == S.CANCELLED:
#             fields.update(cancelled_by=role, cancel_reason=reason[:255])
#         changed = Order.objects.filter(pk=order.pk, status=order.status).update(**fields)
#         if not changed:
#             raise Conflict("Order changed concurrently, retry", code="CONCURRENT_UPDATE")
#         for k, v in fields.items():
#             setattr(order, k, v)
        
#         OrderEvent.objects.create(order=order, type=target, actor_role=role,
#                                   meta={"reason": reason} if reason else {})
        
#         rider_id = order.rider_id
#         oid = str(order.id)
#         if target == S.CANCELLED:
#             dispatch.release_live_offers(order.id, "CANCELLED") # frees rider slot(s)
#         elif target == S.DELIVERED:
#             dispatch.release_live_offers(order.id, "COMPLETED") # rider can take another order        
#         elif target == S.READY:
#             dispatch._enqueue_dispatch(order.id) # async: HTTP request never does dispatch work
            
#         def _after_commit():
#             tracking.sync_meta(order)
#             tracking.publish(oid, "status", {
#                 "order_id": oid, "status": order.status,
#                 "terminal": order.status in TERMINAL,
#                 "rider_id": str(rider_id) if rider_id else None,
#             })
            
#         transaction.on_commit(_after_commit)
#         return order
    
    