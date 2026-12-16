from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from overbae.api.scoping import project_ids_for
from overbae.core.errors import InputValidationError
from overbae.models import AgentSubscription, ManagedAgent, Project
from overbae.services.agents import triggers


class AgentSubscriptionSerializer(serializers.ModelSerializer):
    owner = serializers.CharField(source="owner_membership.user_id", read_only=True, default=None)
    enabled = serializers.SerializerMethodField()

    def get_enabled(self, obj) -> bool:
        return triggers.is_enabled(obj)

    class Meta:
        model = AgentSubscription
        fields = [
            "id",
            "project",
            "agent",
            "name",
            "source",
            "objective",
            "objective_record",
            "filters",
            "enabled",
            "owner",
            "every_seconds",
            "next_at",
        ]
        read_only_fields = fields


class SubscriptionCreateSerializer(serializers.Serializer):
    project = serializers.UUIDField()
    agent = serializers.UUIDField(required=False)
    name = serializers.CharField(max_length=255)
    source = serializers.ChoiceField(choices=sorted(triggers.SOURCES))
    objective = serializers.CharField(max_length=15000)
    objective_id = serializers.UUIDField(required=False)
    filters = serializers.DictField(child=serializers.CharField(max_length=255), required=False)
    every_seconds = serializers.IntegerField(min_value=60, max_value=31536000, required=False)
    approved_plans = serializers.ListField(
        child=serializers.CharField(min_length=64, max_length=64), max_length=20, required=False
    )
    request_key = serializers.CharField(max_length=128)


class SubscriptionStateSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()


class SubscriptionTakeoverSerializer(serializers.Serializer):
    request_key = serializers.CharField(max_length=128, required=False)
    expected_authority_revision = serializers.IntegerField(min_value=1, required=False)


class SubscriptionEventSerializer(serializers.Serializer):
    source_id = serializers.CharField(max_length=255)
    payload = serializers.JSONField()


class AgentOccurrenceSerializer(serializers.Serializer):
    id = serializers.UUIDField(allow_null=True)
    state = serializers.CharField()
    task = serializers.UUIDField(allow_null=True)


class AgentSubscriptionViewSet(viewsets.GenericViewSet):
    serializer_class = AgentSubscriptionSerializer
    filterset_fields = ["project", "agent"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return AgentSubscription.objects.none()
        return (
            AgentSubscription.objects.filter(
                project_id__in=project_ids_for(self.request.user, self.request.auth)
            )
            .select_related("agent", "owner_membership__user")
            .order_by("-created_at")
        )

    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(AgentSubscriptionSerializer(page, many=True).data)

    def retrieve(self, request, pk=None):
        return Response(AgentSubscriptionSerializer(self.get_object()).data)

    @extend_schema(request=SubscriptionCreateSerializer, responses=AgentSubscriptionSerializer)
    def create(self, request):
        body = SubscriptionCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        args = dict(body.validated_data)
        project = get_object_or_404(
            Project, pk=args.pop("project"), pk__in=project_ids_for(request.user, request.auth)
        )
        agent_id = args.pop("agent", None)
        agent = get_object_or_404(ManagedAgent, project=project, pk=agent_id) if agent_id else None
        try:
            row = triggers.create(project, request.user, agent=agent, **args)
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(AgentSubscriptionSerializer(row).data, status=201)

    @extend_schema(request=SubscriptionTakeoverSerializer, responses=AgentSubscriptionSerializer)
    @action(detail=True, methods=["post"], url_path="take-ownership")
    def take_ownership(self, request, pk=None):
        body = SubscriptionTakeoverSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            row = triggers.take_ownership(
                self.get_object(),
                request.user,
                request_key=body.validated_data.get("request_key"),
                expected_revision=body.validated_data.get("expected_authority_revision"),
            )
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(AgentSubscriptionSerializer(row).data)

    @extend_schema(request=SubscriptionStateSerializer, responses=AgentSubscriptionSerializer)
    @action(detail=True, methods=["post"])
    def configure(self, request, pk=None):
        body = SubscriptionStateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        row = self.get_object()
        try:
            triggers.configure(row, request.user, enabled=body.validated_data["enabled"])
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(AgentSubscriptionSerializer(row).data)

    @extend_schema(request=SubscriptionEventSerializer, responses=AgentOccurrenceSerializer)
    @action(detail=True, methods=["post"])
    def events(self, request, pk=None):
        body = SubscriptionEventSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        row = self.get_object()
        if row.source != "webhook":
            raise ValidationError("Only webhook triggers accept external events")
        try:
            receipt = triggers.receive(row, **body.validated_data)
            if receipt:
                triggers.admit(receipt.pk)
                receipt.refresh_from_db()
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(
            AgentOccurrenceSerializer(
                dict(
                    id=receipt.pk if receipt else None,
                    state=receipt.state if receipt else "unmatched",
                    task=receipt.task_id if receipt else None,
                )
            ).data
        )
