from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Role
from common.auth import roles
from common.errors import Forbidden
from tracking import service as tracking

from . import store


class PingSerializer(serializers.Serializer):
    lat = serializers.FloatField(min_value=-90, max_value=90)
    lng = serializers.FloatField(min_value=-180, max_value=180)
    
    def to_internal_value(self, data):
        if isinstance(data, dict) and "lng" not in data:
            data = {**data, "lng": data.get("lon", data.get("longitude"))}
        if isinstance(data, dict) and "lat" not in data:
            data = {**data, "lat": data.get("latitude")}
        return super().to_internal_value(data)

        
class RiderLocationView(APIView):
    """HOT PATH: ~2,000 requests/s at 10k riders. JWT auth needs no DB, storage is Redis,
    so this view never touches Postgres."""
    
    permission_classes = [roles(Role.RIDER, Role.ADMIN)]
    throttle_scope = "location"
    
    @extend_schema(request=PingSerializer, summary="Rider GPS ping (every ~5 s)")
    def post(self, request, rider_id):
        if request.user.role == Role.RIDER and request.user.id != str(rider_id):
            raise Forbidden("You can only send your own location", code="NOT_YOUR_RIDER_ID")
        s = PingSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        lat, lng = s.validated_data["lat"], s.validated_data["lng"]
        speed, order_ids = store.record_ping(rider_id, lat, lng)
        tracking.publish_rider_location(order_ids, rider_id, lat, lng, speed)  # live traking fan-out
        return Response({"ok": True, "online": True})
    
    
    