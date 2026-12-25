from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Role
from common.auth import roles
from common.errors import APIError, NotFound
# from tracking import service as tracking 

from . import services
from .models import Order
from .serializers import CreateOrderSerializer, StatusChangeSerializer, order_to_dict

def can_view(principal, order):
    r = principal.role 
    if r == Role.ADMIN:
        return True
    if r == Role.CUSTOMER:
        return str(order.customer_id) == principal.id 
    if r == Role.RESTAURANT:
        return str(order.restaurant_id) == principal.id 
    if r == Role.RIDER:
        if str(order.rider_id) == principal.id:
            return True
        return order.offers.filter(rider_id=principal.id).exists() # a rider who was offered it
    
    return False


def get_visible_order(principal, order_id, select_restaurant=True):
    qs = Order.objects.select_related("restaurant") if select_restaurant else Order.objects
    order = qs.filter(pk=order_id).first()
    #  404 (not 403) for orders you may not see: do not leak which ids exist
    if not order or not can_view(principal, order):
        raise NotFound("Order not found", code="ORDER_NOT_FOUND")
    return order


class OrderListCreateView(APIView):
    def get_permissions(self):
        return [p() for p in ([roles(Role.CUSTOMER)] if self.request.method == "POST" else self.permission_classes)]

    def get_throttles(self):
        self.throttle_scope = "orders_create" if self.request.method == "POST" else "default"
        return super().get_throttles()
    
    @extend_schema(
        request=CreateOrderSerializer, responses={201: OpenApiTypes.OBJECT},
        parameters=[OpenApiParameter("Idempotency-Key", str, OpenApiParameter.HEADER, required=True,
                                     description="Unique per logical order. Retrying with the same key returns the same order.")],
        summary = "Place an order(customer)",
    )
    def post(self, request):
        key = request.headers.get("Idempotency-Key", "").strip()
        if not key or len(key) > 255:
            raise APIError("Idempotency-Key header is required (1-255 chars)", code="MISSING_IDEMPOTENCY_KEY")
        s = CreateOrderSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        order, created = services.create_order(request.user.id, key, s.validated_data)
        resp = Response(order_to_dict(order), status=201) # replays retur the original 201 too
        if not created:
            resp["Idempotent-Replayed"] = "true"
        return resp
    
    @extend_schema(summary="List my orders (newest first)", responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        p = request.user
        qs = Order.objects.order_by("-created_at")
        if p.role == Role.CUSTOMER:
            qs = qs.filter(customer_id=p.id)
        elif p.role == Role.RESTAURANT:
            qs = qs.filter(restaurant_id=p.id)
        elif p.role == Role.RIDER:
            qs = qs.filter(rider_id=p.id)
        try:
            limit = max(1, min(100, int(request.query_params.get("limit", 20))))
        except ValueError:
            limit = 20 
        status = request.query_params.get("status")
        if status:
            qs = qs.filter(status=status.upper())
        return Response({"orders": [order_to_dict(o) for o in qs[:limit]]})
    
    
class OrderDetailView(APIView):
    @extend_schema(summary="Order with timeline and live tracking", responses={200: OpenApiTypes.OBJECT})
    def get(self, request, order_id):
        order = get_visible_order(request.user, order_id)
        events = list(order.events.all())
        return Response(order_to_dict(order, events=events, tracking=tracking.build_tracking(order)))
    
    
# class OrderStatusView(APIView):
#     @extend_schema(request=StatusChangeSerializer, responses={200: OpenApiTypes.OBJECT},
#                    summary="Change order status (state machine enforced)")
#     def post(self, request, order_id):
#         s = StatusChangeSerializer(data=request.data)
#         s.is_valid(raise_exception=True)
#         order = services.transition(order_id, s.validated_data["status"], request.user,
#                                     s.validated_data.get("reason", ""))
#         return Response(order_to_dict(order))
    
    
    