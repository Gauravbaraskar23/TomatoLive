"""Test hook used by the automated evaluation. Only exists when EVAL_ENABLED=1; otherwise 404."""
import random
import uuid

from django.conf import settings
from django.db import transaction
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema 
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import RiderProfile, Role, User
from common.auth import issue_token
from common.errors import NotFound

TOKEN_TTL = 7 * 24 * 3600


class NearSerializer(serializers.Serializer):
    lat = serializers.FloatField(min_value=-90, max_value=90)
    lng = serializers.FloatField(min_value=-180, max_value=180)


class ActorsSerializer(serializers.Serializer):
    riders = serializers.IntegerField(min_value=0, max_value=2000, default=0)
    restaurants = serializers.IntegerField(min_value=0, max_value=500, default=0)
    customers = serializers.IntegerField(min_value=0, max_value=5000, default=0)
    near = NearSerializer()
    rider_capacity = serializers.IntegerField(min_value=1, max_value=10, default=2)

    
def _jitter(near, radius_km):
    """A random point within ~radius_km of `near` (1 deg lat ~111 km)."""
    d = radius_km / 111.0
    return near["lat"] +random.uniform(-d, d), near["lng"] + random.uniform(-d, d)


class EvalActorsView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []
    
    @extend_schema(request=ActorsSerializer, responses={200: OpenApiTypes.OBJECT}, summary="[eval] vreate test actors with tokens")
    def post(self, request):
        if not settings.EVAL_ENABLED:
            raise NotFound()
        s = ActorsSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        near = d["near"]
        
        def make(role, n, radius_km, prefix):
            users = []
            for i in range(n):
                lat, lng = _jitter(near, radius_km)
                uid = uuid.uuid4()
                users.append(User(id=uid, email=f"{prefix}-{uid.hex[:12]}@eval.local", name=f"{prefix}-{i + 1}",
                                  role=role, lat=lat, lng=lng, password="!")) # "!" = unusable password
            return users
        
        riders = make(Role.RIDER, d["riders"], 2.0, "rider")
        restaurants = make(Role.RESTAURANT, d["restaurants"], 1.5, "restaurant")
        customers = make(Role.CUSTOMER, d["customers"], 3.0, "customer")
        with transaction.atomic():
            User.objects.bulk_create(riders + restaurants + customers)
            RiderProfile.objects.bulk_create([RiderProfile(user=u, capacity=d["rider_capacity"]) for u in riders])
            
        def tok(u):
            return issue_token(u.id, u.role, ttl=TOKEN_TTL)
        
        return Response({
            "riders": [{"id": str(u.id), "token": tok(u), "capacity": d["rider_capacity"]} for u in riders],
            "restaurants": [{"id": str(u.id), "token": tok(u)} for u in restaurants],
            "customers": [{"id": str(u.id), "token": tok(u)} for u in customers],
        })
        
        