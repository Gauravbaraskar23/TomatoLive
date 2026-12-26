"""Tools the support assistant may call. They are the ONLY source of facts for answers:
each one reads real data (Postgres / Redis) and enforces that the caller may see the order."""
from orders.models import Order
from orders.views import can_view
from ops.delays import classify_order
from tracking import service as tracking


def _order(principal, order_id):
    order = Order.objects.select_related("restaurant").filter(pk=order_id).first()
    if not order or not can_view(principal, order):
        return None
    return order


def get_order_status(principal, order_id):
    order = _order(principal, order_id)
    if not order:
        return {"error": "ORDER_NOT_FOUND"}
    events = list(order.events.all())
    return {
        "order_id": str(order.id), "status": order.status, "payment_status": order.payment_status,
        "rider_assigned": bool(order.rider_id), "total": float(order.total),
        "placed_at": order.created_at.isoformat(),
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
        "cancelled_by": order.cancelled_by or None, "cancel_reason": order.cancel_reason or None,
        "timeline": [{"type": e.type, "at": e.at.isoformat()} for e in events][-12:],
    }


def get_live_tracking(principal, order_id):
    order = _order(principal, order_id)
    if not order:
        return {"error": "ORDER_NOT_FOUND"}
    return tracking.build_tracking(order)


def analyze_delay(principal, order_id):
    order = _order(principal, order_id)
    if not order:
        return {"error": "ORDER_NOT_FOUND"}
    return classify_order(order)


REGISTRY = {"get_order_status": get_order_status, "get_live_tracking": get_live_tracking, "analyze_delay": analyze_delay}

_ID = {"type": "object", "properties": {"order_id": {"type": "string", "description": "Order UUID"}}, "required": ["order_id"]}
TOOL_SPECS = [
    {"name": "get_order_status", "description": "Current status, payment status, rider assignment and recent timeline of an order.", "input_schema": _ID},
    {"name": "get_live_tracking", "description": "Rider's last known location, whether the rider is online, and the current ETA in seconds.", "input_schema": _ID},
    {"name": "analyze_delay", "description": "Whether the order is late versus its promised time, by how much, and the classified reason with per-stage durations.", "input_schema": _ID},
]


def run_tool(principal, name, args):
    fn = REGISTRY.get(name)
    if not fn:
        return {"error": f"UNKNOWN_TOOL {name}"}
    return fn(principal, str(args.get("order_id", "")))
