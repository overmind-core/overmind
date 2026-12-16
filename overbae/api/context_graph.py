from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from overbae.api.scoping import project_ids_for
from overbae.models import ContextSnapshot, Project
from overbae.services import context_graph


class ContextSummarySerializer(serializers.Serializer):
    project = serializers.UUIDField()
    generation = serializers.IntegerField()
    coverage = serializers.DictField(child=serializers.IntegerField())
    started_at = serializers.DateTimeField(allow_null=True)
    completed_at = serializers.DateTimeField(allow_null=True)
    nodes = serializers.IntegerField()
    edges = serializers.IntegerField()


class ContextQuerySerializer(serializers.Serializer):
    roots = serializers.ListField(
        child=serializers.CharField(max_length=304), max_length=32, required=False
    )
    kind = serializers.CharField(max_length=48, required=False)
    query = serializers.CharField(max_length=255, required=False, allow_blank=True)
    purpose = serializers.ChoiceField(
        choices=["inspection", "training", "workshop"], default="inspection"
    )
    offset = serializers.IntegerField(min_value=0, default=0)
    limit = serializers.IntegerField(min_value=1, max_value=500, default=100)


class ContextNodeSerializer(serializers.Serializer):
    reference = serializers.CharField()
    label = serializers.CharField()
    fingerprint = serializers.CharField()
    exposure = serializers.CharField()
    facts = serializers.JSONField()
    observed_at = serializers.DateTimeField()


class ContextEdgeSerializer(serializers.Serializer):
    source = serializers.CharField()
    target = serializers.CharField()
    relationship = serializers.CharField()
    evidence = serializers.CharField()


class ContextPageSerializer(serializers.Serializer):
    graph = ContextSummarySerializer()
    nodes = ContextNodeSerializer(many=True)
    edges = ContextEdgeSerializer(many=True)
    total = serializers.IntegerField()
    next_offset = serializers.IntegerField(allow_null=True)


class ContextCaptureSerializer(serializers.Serializer):
    roots = serializers.ListField(
        child=serializers.CharField(max_length=304), min_length=1, max_length=32
    )
    purpose = serializers.ChoiceField(choices=["inspection", "training", "workshop"])
    request_key = serializers.CharField(max_length=128)
    depth = serializers.IntegerField(min_value=0, max_value=4, default=2)


class ContextSnapshotSerializer(serializers.ModelSerializer):
    def to_representation(self, instance):
        result = super().to_representation(instance)
        manifest = context_graph.snapshot_view(instance)
        return {**result, "manifest": manifest, "roots": manifest["roots"]}

    class Meta:
        model = ContextSnapshot
        fields = ["id", "project", "purpose", "roots", "manifest", "fingerprint", "created_at"]
        read_only_fields = fields


class ContextGraphViewSet(viewsets.GenericViewSet):
    serializer_class = ContextSummarySerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Project.objects.none()
        return Project.objects.filter(pk__in=project_ids_for(self.request.user, self.request.auth))

    @extend_schema(responses=ContextSummarySerializer)
    def retrieve(self, request, pk=None):
        return Response(ContextSummarySerializer(context_graph.describe(self.get_object())).data)

    @extend_schema(request=None, responses=ContextSummarySerializer)
    @action(detail=True, methods=["post"])
    def refresh(self, request, pk=None):
        return Response(ContextSummarySerializer(context_graph.refresh(self.get_object())).data)

    @extend_schema(parameters=[ContextQuerySerializer], responses=ContextPageSerializer)
    @action(detail=True, methods=["get"])
    def nodes(self, request, pk=None):
        query = ContextQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        result = context_graph.inspect(self.get_object(), **query.validated_data)
        return Response(ContextPageSerializer(result).data)

    @extend_schema(request=ContextCaptureSerializer, responses=ContextSnapshotSerializer)
    @action(detail=True, methods=["post"])
    def capture(self, request, pk=None):
        body = ContextCaptureSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        snapshot = context_graph.capture(self.get_object(), **body.validated_data)
        return Response(ContextSnapshotSerializer(snapshot).data)


class ContextSnapshotViewSet(viewsets.GenericViewSet):
    serializer_class = ContextSnapshotSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ContextSnapshot.objects.none()
        return ContextSnapshot.objects.filter(
            project_id__in=project_ids_for(self.request.user, self.request.auth)
        )

    @extend_schema(responses=ContextSnapshotSerializer)
    def retrieve(self, request, pk=None):
        return Response(self.get_serializer(get_object_or_404(self.get_queryset(), pk=pk)).data)
