from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Role
from common.auth import roles
from common.errors import NotFound
from orders.models import Order

from . import services


class WebhookEventSerializer(serializers.Serializer): # documentation only
    id = serializers.CharField() 
    type = serializers.CharField()
    data = serializers.DictField()


class PaymentWebhookView(APIView):
    authentication_classes = []  # authenticated by signature, not by JWT
    permission_classes = [AllowAny]
    throttle_classes = []

    extend_schema(
        request=WebhookEventSerializer, responses={200: OpenApiTypes.OBJECT},
        parameters=[OpenApiParameter("X-Signature", str, OpenApiParameter.HEADER, required=True,
                         description="t=<unix>,v1=<hex HMAC-SHA256(secret, '<t>.<raw body>')>")],
        summary = "Payment provider webhook (payment.succeeded)",
    )
    def post(self, request):
        raw = request._request.body # exact bytes that were signed
        result = services.handle_raw(raw, request.headers.get("X-Signature", ""))
        return Response(result)


class MockChargeView(APIView):
    """Stand-in for a checkout: asks the mock provider to pay an order, which then calls the 
    webhook code path with a correctly signed event."""

    permission_classes = [roles(Role.CUSTOMER, Role.ADMIN)]

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT}, summary="Mock provider: pay an order")
    def post(self, request, order_id):
        qs = Order.objects.filter(pk=order_id)
        if request.user.role == Role.CUSTOMER:
            qs = qs.filter(customer_id=request.user.id)
        order = qs.first()
        if not order:
            raise NotFound("Order not found", code="ORDER_NOT_FOUND")
        return Response(services.mock_provider_charge(order))
