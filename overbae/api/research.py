from django.db import transaction
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from pydantic import ValidationError as ContractError
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from overbae.api.scoping import project_ids_for
from overbae.core.errors import InputValidationError
from overbae.models import Project, ResearchAssignment
from overbae.services import research, research_experiments, research_qualification
from overbae.services.research_contract import ResearchRequest
from overbae.tasks.research import advance, qualify


class ResearchQualificationSerializer(serializers.Serializer):
    artifact = serializers.UUIDField()
    cell = serializers.UUIDField()
    request_key = serializers.CharField(max_length=100)
    positive = serializers.CharField(default="1", max_length=100)
    negative = serializers.CharField(default="0", max_length=100)


class ResearchResumeSerializer(serializers.Serializer):
    request_key = serializers.CharField(max_length=100)
    instructions = serializers.CharField(max_length=8000)
    max_model_calls = serializers.IntegerField(required=False, min_value=1, max_value=1000)


class ResearchInputSerializer(serializers.Serializer):
    project = serializers.UUIDField()
    request_key = serializers.CharField(max_length=100)
    objective = serializers.CharField(max_length=16000)
    capability = serializers.UUIDField(required=False, allow_null=True)
    task = serializers.JSONField(default=dict)
    acceptance = serializers.JSONField(default=dict)
    context_roots = serializers.ListField(child=serializers.CharField(), default=list)
    sealed_cells = serializers.ListField(child=serializers.UUIDField(), default=list)
    constraints = serializers.JSONField(default=dict)
    budget = serializers.JSONField(default=dict)

    def validate(self, attrs):
        if set(self.initial_data) - set(self.fields):
            raise ValidationError("Unknown research assignment fields")
        try:
            ResearchRequest.model_validate(
                {key: value for key, value in attrs.items() if key != "project"}
            )
        except ContractError as exc:
            raise ValidationError("Supply a task or capability and valid research limits") from exc
        return attrs


class ResearchSerializer(serializers.ModelSerializer):
    record = serializers.SerializerMethodField()

    def get_record(self, obj) -> dict:
        record = research.describe(obj)
        if hasattr(obj, "execution"):
            record["flow"] = research_experiments.run_record(obj)
        return record

    class Meta:
        model = ResearchAssignment
        fields = ["id", "project", "capability", "state", "record", "created_at", "completed_at"]
        read_only_fields = fields


class ResearchViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    serializer_class = ResearchSerializer
    filterset_fields = ["project", "state", "capability"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ResearchAssignment.objects.none()
        return (
            ResearchAssignment.objects.filter(
                project_id__in=project_ids_for(self.request.user, self.request.auth)
            )
            .select_related("context", "execution__revision")
            .order_by("-created_at")
        )

    @extend_schema(request=ResearchInputSerializer, responses={201: ResearchSerializer})
    def create(self, request):
        body = ResearchInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        values = dict(body.validated_data)
        project = get_object_or_404(
            Project, pk=values.pop("project"), pk__in=project_ids_for(request.user, request.auth)
        )
        try:
            with transaction.atomic():
                assignment = research.create(project, user=request.user, **values)
                owner = assignment.agents.get(parent__isnull=True)
                transaction.on_commit(lambda: advance.delay(str(owner.pk)), robust=True)
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from exc
        return Response(ResearchSerializer(assignment).data, status=201)

    @extend_schema(request=None, responses=ResearchSerializer)
    @action(detail=True, methods=["post"])
    def stop(self, request, pk=None):
        return Response(ResearchSerializer(research.stop(self.get_object())).data)

    @extend_schema(request=ResearchResumeSerializer, responses=ResearchSerializer)
    @action(detail=True, methods=["post"])
    def resume(self, request, pk=None):
        body = ResearchResumeSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                assignment = research.resume(self.get_object(), **body.validated_data)
                owner = assignment.agents.get(parent__isnull=True)
                transaction.on_commit(lambda: advance.delay(str(owner.pk)), robust=True)
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from exc
        return Response(ResearchSerializer(assignment).data)

    @extend_schema(request=ResearchQualificationSerializer, responses=ResearchSerializer)
    @action(detail=True, methods=["post"])
    def qualify(self, request, pk=None):
        body = ResearchQualificationSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        assignment = self.get_object()
        try:
            with transaction.atomic():
                receipt = research_qualification.request(assignment, **body.validated_data)
                transaction.on_commit(lambda: qualify.delay(str(receipt.pk)), robust=True)
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from exc
        return Response(ResearchSerializer(assignment).data)

    @extend_schema(responses={(200, "application/octet-stream"): bytes})
    @action(detail=True, methods=["get"], url_path=r"artifacts/(?P<artifact>[^/.]+)")
    def artifact(self, request, pk=None, artifact=None):
        retained = get_object_or_404(self.get_object().artifacts, pk=artifact)
        return FileResponse(retained.file.open("rb"), as_attachment=True)
