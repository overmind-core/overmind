from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from overbae.api.scoping import project_ids_for
from overbae.models import (
    TrainingAgentRun,
    TrainingControl,
    TrainingExecution,
    TrainingObservation,
    TrainingProgram,
)
from overbae.services import training_execution


class TrainingControlSerializer(serializers.ModelSerializer):
    class Meta:
        model = TrainingControl
        fields = [
            "id",
            "execution",
            "operation",
            "arguments",
            "expected_revision",
            "origin",
            "reason",
            "state",
            "receipt",
            "verification",
            "created_at",
            "acknowledged_at",
        ]
        read_only_fields = fields


class TrainingControlRequestSerializer(serializers.Serializer):
    request_key = serializers.CharField(max_length=128)
    expected_revision = serializers.IntegerField(min_value=0)
    operation = serializers.ChoiceField(
        choices=["stop", "finish", "checkpoint", "evaluate", "set_learning_rate", "set_clip_norm"]
    )
    arguments = serializers.JSONField(default=dict)
    reason = serializers.CharField(max_length=4000)


class TrainingProgramSerializer(serializers.ModelSerializer):
    class Meta:
        model = TrainingProgram
        fields = ["id", "fingerprint", "context", "files", "manifest", "created_at"]
        read_only_fields = fields


class TrainingExecutionSerializer(serializers.ModelSerializer):
    program = TrainingProgramSerializer()
    controls = TrainingControlSerializer(many=True)

    class Meta:
        model = TrainingExecution
        fields = [
            "id",
            "job",
            "program",
            "context",
            "recovery_checkpoint",
            "generation",
            "state",
            "qualification",
            "limits",
            "configuration",
            "revision",
            "observed_sequence",
            "monitoring",
            "cost_usd",
            "started_at",
            "completed_at",
            "created_at",
            "controls",
        ]
        read_only_fields = fields


class TrainingAgentRunSerializer(serializers.ModelSerializer):
    class Meta:
        model = TrainingAgentRun
        fields = [
            "id",
            "job",
            "execution",
            "context",
            "reason",
            "state",
            "result",
            "usage",
            "model",
            "error",
            "created_at",
            "completed_at",
        ]
        read_only_fields = fields


class TrainingObservationSerializer(serializers.ModelSerializer):
    class Meta:
        model = TrainingObservation
        fields = ["sequence", "kind", "step", "payload", "observed_at"]
        read_only_fields = fields


class TrainingEventQuerySerializer(serializers.Serializer):
    after = serializers.IntegerField(min_value=0, default=0)


class TrainingJobQuerySerializer(serializers.Serializer):
    job = serializers.UUIDField()


class TrainingExecutionViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = TrainingExecutionSerializer
    pagination_class = None

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return TrainingExecution.objects.none()
        return (
            TrainingExecution.objects.filter(
                job__project_id__in=project_ids_for(self.request.user, self.request.auth)
            )
            .select_related("program")
            .prefetch_related("controls")
            .order_by("generation")
        )

    @extend_schema(
        parameters=[TrainingJobQuerySerializer], responses=TrainingExecutionSerializer(many=True)
    )
    def list(self, request, *args, **kwargs):
        query = TrainingJobQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(
            self.get_serializer(
                self.get_queryset().filter(job_id=query.validated_data["job"]), many=True
            ).data
        )

    @extend_schema(request=TrainingControlRequestSerializer, responses=TrainingControlSerializer)
    @action(detail=True, methods=["post"])
    def control(self, request, pk=None):
        body = TrainingControlRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        control = training_execution.request_control(
            self.get_object(), origin="user", **body.validated_data
        )
        return Response(TrainingControlSerializer(control).data)

    @extend_schema(
        parameters=[TrainingEventQuerySerializer],
        responses=TrainingObservationSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def events(self, request, pk=None):
        query = TrainingEventQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        events = (
            self.get_object()
            .observations.filter(sequence__gt=query.validated_data["after"])
            .order_by("sequence")[:100]
        )
        return Response(TrainingObservationSerializer(events, many=True).data)


class TrainingAgentRunViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = TrainingAgentRunSerializer
    pagination_class = None

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return TrainingAgentRun.objects.none()
        return TrainingAgentRun.objects.filter(
            job__project_id__in=project_ids_for(self.request.user, self.request.auth)
        ).order_by("created_at")

    @extend_schema(
        parameters=[TrainingJobQuerySerializer], responses=TrainingAgentRunSerializer(many=True)
    )
    def list(self, request, *args, **kwargs):
        query = TrainingJobQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(
            self.get_serializer(
                self.get_queryset().filter(job_id=query.validated_data["job"]), many=True
            ).data
        )
