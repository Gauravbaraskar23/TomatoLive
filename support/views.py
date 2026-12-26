from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from . import agent


class AskSerializer(serializers.Serializer):
    question = serializers.CharField(max_length=1000)
    order_id = serializers.UUIDField(required=False)


class SupportAskView(APIView):
    throttle_scope = "support"

    @extend_schema(request=AskSerializer, responses={200: OpenApiTypes.OBJECT},
                   summary='Ask "where is my order?" / "why is it late?" (answers come from tool calls on real data)')
    def post(self, request):
        s = AskSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        return Response(agent.ask(request.user, s.validated_data["question"], s.validated_data.get("order_id")))
