from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.response import Response

from overbae.api.scoping import project_ids_for
from overbae.core.errors import InputValidationError
from overbae.models import ExperimentAsset, Project
from overbae.services import experiment_assets


class AssetSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExperimentAsset
        fields = [
            "id",
            "project",
            "kind",
            "name",
            "definition",
            "fingerprint",
            "parent",
            "created_at",
        ]
        read_only_fields = fields


class AssetInputSerializer(serializers.Serializer):
    project = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=["candidate", "component", "suite"])
    name = serializers.CharField(max_length=255)
    specification = serializers.JSONField()
    parent = serializers.UUIDField(required=False, allow_null=True)
    request_key = serializers.CharField(max_length=128)


class ExperimentAssetViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    serializer_class = AssetSerializer
    filterset_fields = ["project", "kind"]
    search_fields = ["name"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ExperimentAsset.objects.none()
        return ExperimentAsset.objects.filter(
            project_id__in=project_ids_for(self.request.user, self.request.auth)
        ).order_by("-created_at")

    @extend_schema(request=AssetInputSerializer, responses={201: AssetSerializer})
    def create(self, request):
        body = AssetInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        arguments = dict(body.validated_data)
        project = get_object_or_404(
            Project, pk=arguments.pop("project"), pk__in=project_ids_for(request.user, request.auth)
        )
        try:
            asset = experiment_assets.publish(project, request.user, **arguments)
        except InputValidationError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return Response(AssetSerializer(asset).data, status=201)
