from urllib.parse import urlencode

from django.conf import settings
from django.http import HttpResponseRedirect
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from overbae.api.scoping import project_ids_for
from overbae.core.errors import InputValidationError
from overbae.models import Project
from overbae.services import slack


class SlackStatusSerializer(serializers.Serializer):
    configured = serializers.BooleanField()
    connected = serializers.BooleanField()
    workspace_name = serializers.CharField(allow_blank=True)
    channel_name = serializers.CharField(allow_blank=True)
    enabled = serializers.BooleanField()
    notify_completed = serializers.BooleanField()
    notify_failed = serializers.BooleanField()
    last_sent_at = serializers.DateTimeField(allow_null=True)
    delivery_error = serializers.CharField(allow_blank=True)


class SlackPreferencesSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(required=False)
    notify_completed = serializers.BooleanField(required=False)
    notify_failed = serializers.BooleanField(required=False)


class SlackAuthorizeSerializer(serializers.Serializer):
    url = serializers.URLField()


class SlackTestRequestSerializer(serializers.Serializer):
    request_key = serializers.UUIDField()


class SlackDeliverySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.CharField()


class SlackRunNotificationSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    available = serializers.BooleanField(read_only=True)
    channel_name = serializers.CharField(read_only=True, allow_blank=True)
    delivery_status = serializers.CharField(read_only=True, allow_blank=True)


class SlackIntegrationViewSet(viewsets.GenericViewSet):
    serializer_class = SlackStatusSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Project.objects.none()
        return Project.objects.filter(pk__in=project_ids_for(self.request.user, self.request.auth))

    def retrieve(self, request, pk=None):
        return Response(SlackStatusSerializer(slack.connection_status(self.get_object())).data)

    @extend_schema(request=SlackRunNotificationSerializer, responses=SlackRunNotificationSerializer)
    @action(detail=True, methods=["get", "patch"], url_path=r"runs/(?P<run>[0-9a-f-]{36})")
    def run_notification(self, request, pk=None, run=None):
        enabled = None
        if request.method == "PATCH":
            body = SlackRunNotificationSerializer(data=request.data)
            body.is_valid(raise_exception=True)
            enabled = body.validated_data["enabled"]
        result = slack.run_notification(self.get_object(), run, enabled=enabled)
        return Response(SlackRunNotificationSerializer(result).data)

    @extend_schema(request=SlackPreferencesSerializer, responses=SlackStatusSerializer)
    def partial_update(self, request, pk=None):
        body = SlackPreferencesSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        result = slack.update_connection(self.get_object(), **body.validated_data)
        return Response(SlackStatusSerializer(result).data)

    @extend_schema(request=None, responses=SlackAuthorizeSerializer)
    @action(detail=True, methods=["post"])
    def authorize(self, request, pk=None):
        url = slack.begin_authorization(self.get_object(), request.user)
        return Response(SlackAuthorizeSerializer({"url": url}).data)

    @extend_schema(request=None, responses=SlackStatusSerializer)
    @action(detail=True, methods=["post"])
    def disconnect(self, request, pk=None):
        project = self.get_object()
        slack.disconnect(project)
        return Response(SlackStatusSerializer(slack.connection_status(project)).data)

    @extend_schema(request=SlackTestRequestSerializer, responses=SlackDeliverySerializer)
    @action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        body = SlackTestRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        delivery = slack.queue_test(self.get_object(), body.validated_data["request_key"])
        return Response(SlackDeliverySerializer(delivery).data, status=202)


class SlackCallbackView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(exclude=True)
    def get(self, request):
        query = {"slack": "error"}
        try:
            project = slack.finish_authorization(
                request.query_params.get("state", "")[:256],
                request.query_params.get("code", "")[:1024],
            )
            query = {"projectId": str(project.pk), "slack": "connected"}
        except InputValidationError:
            pass
        response = HttpResponseRedirect(
            f"{settings.FRONTEND_URL.rstrip('/')}/integrations?{urlencode(query)}"
        )
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response
