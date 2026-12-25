from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenAPiParameter, extend_schema
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Role
from common.auth import roles
from common.errors import NotFound
from orders.models import Order

from . import services



