from django.core import signing
from drf_spectacular.utils import extend_schema
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from overbae.api.research_runtime_serializers import (
    EventProjectionSerializer,
    EventReceiptSerializer,
    MessageAcknowledgementSerializer,
    NativeDispatchSerializer,
    NativeResultSerializer,
    RuntimeBootstrapSerializer,
    RuntimeHeartbeatSerializer,
)
from overbae.core.errors import InputValidationError
from overbae.models import ResearchAgent
from overbae.services import research_runtime


class RuntimeAuthentication(BaseAuthentication):
    def authenticate(self, request):
        scheme, _, value = request.headers.get("Authorization", "").partition(" ")
        if scheme != "Bearer" or not value:
            raise AuthenticationFailed("A research runtime token is required")
        try:
            agent, identity = research_runtime.authenticate(value)
        except (signing.BadSignature, ResearchAgent.DoesNotExist, KeyError, ValueError, TypeError):
            raise AuthenticationFailed("The research runtime token is invalid or expired") from None
        return agent.assignment.created_by, identity

    def authenticate_header(self, request):
        return "Bearer"


class RuntimeView(APIView):
    authentication_classes = [RuntimeAuthentication]
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, InputValidationError):
            exc = ValidationError(str(exc))
        return super().handle_exception(exc)


class NativeDispatchView(RuntimeView):
    @extend_schema(exclude=True)
    def post(self, request):
        incoming = NativeDispatchSerializer(data=request.data)
        incoming.is_valid(raise_exception=True)
        result = research_runtime.dispatch(request.auth, **incoming.validated_data)
        return Response(NativeResultSerializer(result).data)


class EventProjectionView(RuntimeView):
    @extend_schema(exclude=True)
    def post(self, request):
        incoming = EventProjectionSerializer(data=request.data)
        incoming.is_valid(raise_exception=True)
        saved = research_runtime.project_event(request.auth, **incoming.validated_data)
        return Response(
            EventReceiptSerializer({"event_id": saved.pk, "sequence": saved.sdk_sequence}).data
        )


class RuntimeBootstrapView(RuntimeView):
    @extend_schema(exclude=True)
    def post(self, request):
        return Response(RuntimeBootstrapSerializer(research_runtime.bootstrap(request.auth)).data)


class RuntimeHeartbeatView(RuntimeView):
    @extend_schema(exclude=True)
    def post(self, request):
        return Response(RuntimeHeartbeatSerializer(research_runtime.heartbeat(request.auth)).data)


class MessageAcknowledgementView(RuntimeView):
    @extend_schema(exclude=True)
    def post(self, request):
        incoming = MessageAcknowledgementSerializer(data=request.data)
        incoming.is_valid(raise_exception=True)
        research_runtime.acknowledge_message(request.auth, **incoming.validated_data)
        return Response(status=204)
