from collections import Counter
from datetime import timedelta

from django.db.models import Count
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Role
from common.auth import roles
from dispatch import services as dispatch
from dispatch.models import LIVE, Offer
from orders.models import Order

from .delays import classify_order


class MetricsView(APIView):
    permission_classes = [roles(Role.ADMIN)]

    @extend_schema(responses={200: OpenApiTypes.OBJECT}, summary="Ops metrics incl. surge state")
    def get(self, request):
        by_status = dict(Order.objects.values_list("status").annotate(n=Count("id")))
        return Response({
            "orders_by_status": by_status,
            "live_offers": Offer.objects.filter(status__in=LIVE).count(),
            "surge": dispatch.surge_state(),
        })


class DelaysView(APIView):
    permission_classes = [roles(Role.ADMIN)]

    @extend_schema(responses={200: OpenApiTypes.OBJECT}, summary="Late orders from the last N hours, classified by reason")
    def get(self, request):
        try:
            hours = max(1, min(168, int(request.query_params.get("hours", 24))))
        except ValueError:
            hours = 24
        since = timezone.now() - timedelta(hours=hours)
        orders = Order.objects.filter(created_at__gte=since).exclude(status="CANCELLED").prefetch_related("events")[:2000]
        late = [c for c in (classify_order(o) for o in orders) if c["is_late"]]
        late.sort(key=lambda c: -c["late_by_seconds"])
        return Response({
            "window_hours": hours,
            "late_count": len(late),
            "by_reason": dict(Counter(c["reason"] for c in late)),
            "orders": late[:100],
        })
