from django.shortcuts import render
from django.db import IntegrityError, transaction
from drf_spectacular.utils import extend_schema
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from common.auth import issue_token
from common.errors import Conflict, Unauthorized

from .models import RiderProfile, Role, User
from .serializers import LoginSerializer, RegisterSerializer, user_to_dict


def _auth_payload(user, status=200):
    token = issue_token(user.id, user.role)
    return Response({"access_token": token, "token_type": "bearer", "user": user_to_dict(user)}, status=status)


class RegisterView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_scope = "auth"
    
    @extend_schema(request=RegisterSerializer, summary="Create a customer, reataurant or rider account")
    def post(self, request):
        s = RegisterSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        try:
            with transaction.atomic():
                user = User.objects.create_user(
                    email=d["email"], password=d["password"], name=d["name"], role=d["role"],
                    lat=d.get("lat"), lng=d.get("lng"),
                )
                if d["role"] == Role.RIDER:
                    RiderProfile.objects.create(user=user, capacity=d["capacity"])
        except IntegrityError:
            raise Conflict("Email already registered", code="EMAIL_TAKEN")
        return _auth_payload(user, status=201)
    

class LoginView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_scope = "auth"
    
    @extend_schema(request=LoginSerializer, summary="Exchange email + password for a JWT")
    def post(self, request):
        s = LoginSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        user = User.objects.filter(email__iexact=s.validated_data["email"], is_active=True).first()
        if not user or not user.check_password(s.validated_data["password"]):
            raise Unauthorized("Wrong email or password", code="INVALID_CREDENTIALS")
        return _auth_payload(user)
    
class MeView(APIView):
    @extend_schema(summary="Current user")
    def get(self, request):
        user = User.objects.select_related("rider").filter(pk=request.user.id).first()
        if not user:
            raise Unauthorized("User no longer exists", code="INVALID_TOKEN")
        return Response(user_to_dict(user))

