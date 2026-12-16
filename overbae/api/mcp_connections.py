from urllib.parse import urlencode

from django.conf import settings
from django.http import HttpResponseRedirect
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from overbae.api.scoping import project_ids_for
from overbae.core.errors import InputValidationError
from overbae.models import Project
from overbae.services import agent_mcp
from overbae.services.agent_mcp import PRESETS


class McpToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField()
    enabled = serializers.BooleanField()


class McpConnectionSerializer(serializers.Serializer):
    provider = serializers.CharField()
    label = serializers.CharField()
    connected = serializers.BooleanField()
    enabled = serializers.BooleanField()
    tool_count = serializers.IntegerField()
    tools = McpToolSerializer(many=True)


class McpConnectionListSerializer(serializers.Serializer):
    connections = McpConnectionSerializer(many=True)


class McpAuthorizeRequestSerializer(serializers.Serializer):
    provider = serializers.ChoiceField(choices=sorted(PRESETS))


class McpAuthorizeSerializer(serializers.Serializer):
    url = serializers.URLField()


class McpDisconnectSerializer(serializers.Serializer):
    provider = serializers.ChoiceField(choices=sorted(PRESETS))


class McpSetEnabledSerializer(serializers.Serializer):
    provider = serializers.ChoiceField(choices=sorted(PRESETS))
    enabled = serializers.BooleanField()
    tool = serializers.CharField(required=False)


class McpConnectionViewSet(viewsets.GenericViewSet):
    serializer_class = McpConnectionListSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Project.objects.none()
        return Project.objects.filter(pk__in=project_ids_for(self.request.user, self.request.auth))

    @extend_schema(responses=McpConnectionListSerializer)
    def retrieve(self, request, pk=None):
        project = self.get_object()
        return Response(
            McpConnectionListSerializer({"connections": agent_mcp.statuses(project)}).data
        )

    @extend_schema(request=McpAuthorizeRequestSerializer, responses=McpAuthorizeSerializer)
    @action(detail=True, methods=["post"])
    def authorize(self, request, pk=None):
        body = McpAuthorizeRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            url = agent_mcp.begin_authorization(
                self.get_object(),
                request.user,
                body.validated_data["provider"],
                request.build_absolute_uri("/api/mcp-connections/callback/"),
            )
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from None
        return Response(McpAuthorizeSerializer({"url": url}).data)

    @extend_schema(request=McpDisconnectSerializer, responses=McpConnectionSerializer)
    @action(detail=True, methods=["post"])
    def disconnect(self, request, pk=None):
        body = McpDisconnectSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        result = agent_mcp.disconnect(self.get_object(), body.validated_data["provider"])
        return Response(McpConnectionSerializer(result).data)

    @extend_schema(request=McpSetEnabledSerializer, responses=McpConnectionSerializer)
    @action(detail=True, methods=["post"], url_path="set-enabled")
    def set_enabled(self, request, pk=None):
        body = McpSetEnabledSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            result = agent_mcp.set_enabled(self.get_object(), **body.validated_data)
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from None
        return Response(McpConnectionSerializer(result).data)


class McpCallbackView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(exclude=True)
    def get(self, request):
        query = {"huggingface": "error"}
        try:
            project = agent_mcp.finish_authorization(
                request.query_params.get("state", "")[:256],
                request.query_params.get("code", "")[:2048],
            )
            query = {"projectId": str(project.pk), "huggingface": "connected"}
        except InputValidationError:
            pass
        response = HttpResponseRedirect(
            f"{settings.FRONTEND_URL.rstrip('/')}/integrations?{urlencode(query)}"
        )
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response
