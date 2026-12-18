from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from overbae.api.agent_tasks import AgentTaskDetailSerializer
from overbae.api.live_detail import LiveDetailMixin
from overbae.api.scoping import project_ids_for
from overbae.core.errors import InputValidationError
from overbae.models import AgentChat, Project
from overbae.services.agents import activity, tasks


class ChatCreateSerializer(serializers.Serializer):
    project = serializers.UUIDField()
    request_key = serializers.CharField(max_length=128)


class ChatMessageInputSerializer(serializers.Serializer):
    text = serializers.CharField(max_length=15000)
    request_key = serializers.CharField(max_length=128)
    task = serializers.UUIDField(required=False)


class ChatCancelSerializer(serializers.Serializer):
    task = serializers.UUIDField()


class ChatMessageSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    task = serializers.UUIDField()
    role = serializers.CharField()
    text = serializers.CharField()
    created_at = serializers.DateTimeField()


class ChatSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    project = serializers.UUIDField()
    title = serializers.CharField()
    created_at = serializers.DateTimeField()
    messages = ChatMessageSerializer(many=True)
    tasks = AgentTaskDetailSerializer(many=True)


class ChatSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()
    created_at = serializers.DateTimeField()


class AgentChatViewSet(LiveDetailMixin, viewsets.GenericViewSet):
    serializer_class = ChatSerializer
    filterset_fields = ["project"]
    search_fields = ["title"]

    def live_channel(self):
        return activity.chat_channel(self.kwargs["pk"])

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return AgentChat.objects.none()
        return (
            AgentChat.objects.filter(
                project_id__in=project_ids_for(self.request.user, self.request.auth),
                created_by=self.request.user,
            )
            .select_related("project")
            .order_by("-created_at")
        )

    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(
            ChatSerializer([tasks.describe(c) for c in page], many=True).data
        )

    @extend_schema(responses=ChatSummarySerializer(many=True))
    @action(detail=False, methods=["get"])
    def history(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(ChatSummarySerializer(page, many=True).data)

    def retrieve(self, request, pk=None):
        return Response(ChatSerializer(tasks.describe(self.get_object())).data)

    @extend_schema(request=ChatCreateSerializer, responses={201: ChatSerializer})
    def create(self, request):
        body = ChatCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        project = get_object_or_404(
            Project,
            pk=body.validated_data["project"],
            pk__in=project_ids_for(request.user, request.auth),
        )
        try:
            chat = tasks.create_chat(project, request.user, body.validated_data["request_key"])
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(ChatSerializer(tasks.describe(chat)).data, status=201)

    @extend_schema(request=ChatMessageInputSerializer, responses=ChatSerializer)
    @action(detail=True, methods=["post"])
    def messages(self, request, pk=None):
        body = ChatMessageInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        chat = self.get_object()
        args = dict(body.validated_data)
        try:
            tasks.send(
                chat, text=args["text"], request_key=args["request_key"], task_id=args.get("task")
            )
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(ChatSerializer(tasks.describe(chat)).data)

    @extend_schema(request=ChatCancelSerializer, responses=ChatSerializer)
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        body = ChatCancelSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        chat = self.get_object()
        try:
            tasks.cancel(chat, body.validated_data["task"])
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(ChatSerializer(tasks.describe(chat)).data)
