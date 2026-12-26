from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Role
from common.auth import roles
from common.errors import Forbidden
from orders.serializers import order_to_dict

from . import services
from .models import Offer, OfferStatus


def _check_rider(request, rider_id):
    if request.user.role == Role.RIDER and request.user.id != str(rider_id):
        raise Forbidden("These are not your offers", code="NOT_YOUR_RIDER_ID")


class RiderOffersView(APIView):
    permission_classes = [roles(Role.RIDER, Role.ADMIN)]

    @extend_schema(summary="Open (pending, not yet expired) offers for a rider", responses={200: OpenApiTypes.OBJECT})
    def get(self, request, rider_id):
        _check_rider(request, rider_id)
        offers = (Offer.objects.filter(rider_id=rider_id, status=OfferStatus.PENDING, expires_at__gt=timezone.now())
                  .select_related("order__restaurant").order_by("created_at"))
        return Response({"offers": [{
            "offer_id": str(o.id), "order_id": str(o.order_id), "status": o.status,
            "expires_at": o.expires_at.isoformat(), "distance_m": o.distance_m,
            "pickup": {"lat": o.order.restaurant.lat, "lng": o.order.restaurant.lng},
            "dropoff": {"lat": o.order.delivery_lat, "lng": o.order.delivery_lng},
        } for o in offers]})


class AcceptOfferView(APIView):
    permission_classes = [roles(Role.RIDER)]

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT},
                   summary="Accept an offer (409 OFFER_EXPIRED if the 30 s window has passed)")
    def post(self, request, rider_id, offer_id):
        _check_rider(request, rider_id)
        offer = services.accept_offer(rider_id, offer_id)
        order = offer.order
        return Response({"offer_id": str(offer.id), "order_id": str(order.id), "status": offer.status,
                         "order": order_to_dict(order)})


class DeclineOfferView(APIView):
    permission_classes = [roles(Role.RIDER)]

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT}, summary="Decline an offer (next rider is tried at once)")
    def post(self, request, rider_id, offer_id):
        _check_rider(request, rider_id)
        offer = services.decline_offer(rider_id, offer_id)
        return Response({"offer_id": str(offer.id), "order_id": str(offer.order_id), "status": offer.status})
