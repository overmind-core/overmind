from django.db.models import Case, OuterRef, Subquery, When
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from overbae.api.agent_tasks import AgentTaskDetailSerializer
from overbae.api.scoping import project_ids_for
from overbae.core.errors import InputValidationError
from overbae.models import AgentTask, ManagedAgent, Project
from overbae.services import managed_agents
from overbae.services.agents import tasks as agent_tasks


class ManagedAgentCreateSerializer(serializers.Serializer):
    project = serializers.UUIDField()
    name = serializers.CharField(max_length=255)
    icon = serializers.CharField(max_length=90000, default="agent")
    goal = serializers.CharField(max_length=15000)
    request_key = serializers.CharField(max_length=128)


class AgentSettingsSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(required=False)
    name = serializers.CharField(max_length=255, required=False)
    icon = serializers.CharField(max_length=90000, required=False)
    goal = serializers.CharField(max_length=15000, required=False)


class AgentTaskInputSerializer(serializers.Serializer):
    text = serializers.CharField(max_length=15000)
    request_key = serializers.CharField(max_length=128)


class ManagedAgentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    project = serializers.UUIDField()
    name = serializers.CharField()
    icon = serializers.CharField()
    goal = serializers.CharField()
    specialty = serializers.CharField(allow_null=True)
    enabled = serializers.BooleanField()
    created_at = serializers.DateTimeField()


class AgentCardSerializer(ManagedAgentSerializer):
    project = serializers.UUIDField(source="project_id")
    activity_state = serializers.CharField(allow_null=True)


class ManagedAgentViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    serializer_class = ManagedAgentSerializer
    filterset_fields = ["project"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ManagedAgent.objects.none()
        return (
            ManagedAgent.objects.filter(
                project_id__in=project_ids_for(self.request.user, self.request.auth)
            )
            .select_related("project")
            .order_by("-created_at")
        )

    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(
            ManagedAgentSerializer(
                [managed_agents.describe(agent) for agent in page], many=True
            ).data
        )

    @extend_schema(responses=AgentCardSerializer(many=True))
    @action(detail=False, methods=["get"])
    def cards(self, request):
        activity = (
            AgentTask.objects.filter(agent_id=OuterRef("pk"))
            .annotate(
                priority=Case(
                    When(state="running", then=0),
                    When(state="queued", then=1),
                    When(state="waiting", then=2),
                    default=3,
                )
            )
            .order_by("priority", "-created_at", "-id")
        )
        rows = (
            self.filter_queryset(self.get_queryset())
            .annotate(
                activity_state=Subquery(activity.values("state")[:1]),
            )
            .annotate(
                attention=Case(
                    When(activity_state__in=["running", "queued"], then=0),
                    When(activity_state__in=["failed", "blocked"], then=1),
                    When(activity_state="waiting", then=2),
                    default=3,
                )
            )
        )
        page = self.paginate_queryset(rows.order_by("attention", "name", "id"))
        return self.get_paginated_response(AgentCardSerializer(page, many=True).data)

    @extend_schema(responses=ManagedAgentSerializer)
    def retrieve(self, request, pk=None):
        return Response(ManagedAgentSerializer(managed_agents.describe(self.get_object())).data)

    @extend_schema(request=ManagedAgentCreateSerializer, responses={201: ManagedAgentSerializer})
    def create(self, request):
        if {"workflows", "reuse"} & set(request.data):
            raise ValidationError("Agent setup accepts a role and identity only.")
        body = ManagedAgentCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        args = dict(body.validated_data)
        project = get_object_or_404(
            Project, pk=args.pop("project"), pk__in=project_ids_for(request.user, request.auth)
        )
        try:
            agent = managed_agents.create(project, request.user, **args)
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from exc
        return Response(ManagedAgentSerializer(managed_agents.describe(agent)).data, status=201)

    @extend_schema(request=AgentTaskInputSerializer, responses=AgentTaskDetailSerializer)
    @action(detail=True, methods=["post"], pagination_class=None)
    def tasks(self, request, pk=None):
        body = AgentTaskInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            task = agent_tasks.submit(self.get_object(), request.user, **body.validated_data)
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from exc
        return Response(AgentTaskDetailSerializer(agent_tasks.describe_task(task)).data)

    @extend_schema(responses=AgentTaskDetailSerializer(many=True))
    @tasks.mapping.get
    def task_history(self, request, pk=None):
        rows = (
            AgentTask.objects.filter(agent=self.get_object())
            .select_related("agent")
            .order_by("-created_at")[:20]
        )
        return Response(
            AgentTaskDetailSerializer(
                [agent_tasks.describe_task(row) for row in rows], many=True
            ).data
        )

    @extend_schema(request=AgentSettingsSerializer, responses=ManagedAgentSerializer)
    @action(detail=True, methods=["post"])
    def configure(self, request, pk=None):
        body = AgentSettingsSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            agent = managed_agents.configure(self.get_object(), request.user, **body.validated_data)
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(ManagedAgentSerializer(managed_agents.describe(agent)).data)
