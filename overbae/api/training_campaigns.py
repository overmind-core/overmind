from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from pydantic import ValidationError as ContractError
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from overbae.api.scoping import project_ids_for
from overbae.core.errors import InputValidationError
from overbae.models import Project, TrainingCampaign
from overbae.services import training_campaigns
from overbae.services.training_campaign_contract import CampaignRequest
from overbae.tasks.training_campaigns import advance


class TrainingCampaignInputSerializer(serializers.Serializer):
    project = serializers.UUIDField()
    request_key = serializers.CharField(max_length=100)
    task = serializers.CharField(max_length=12000)
    train_cell = serializers.UUIDField()
    development_cell = serializers.UUIDField()
    final_cell = serializers.UUIDField(required=False, allow_null=True)
    allowed_models = serializers.ListField(
        child=serializers.CharField(), min_length=1, max_length=32
    )
    fixed_recipe = serializers.JSONField(default=dict)
    defaults = serializers.JSONField(default=dict)
    budget = serializers.JSONField()
    metric = serializers.CharField(max_length=100)
    direction = serializers.ChoiceField(choices=["minimize", "maximize"])
    qualification = serializers.JSONField(required=False, allow_null=True)

    def validate(self, attrs):
        if set(self.initial_data) - set(self.fields):
            raise ValidationError("Unknown campaign fields")
        try:
            CampaignRequest.model_validate(
                {key: value for key, value in attrs.items() if key != "project"}
            )
        except ContractError:
            raise ValidationError(
                "Supply valid campaign constraints, defaults and budget"
            ) from None
        return attrs


class TrainingCampaignSerializer(serializers.ModelSerializer):
    record = serializers.SerializerMethodField()

    def get_record(self, obj) -> dict:
        return training_campaigns.describe(obj)

    class Meta:
        model = TrainingCampaign
        fields = ["id", "project", "state", "record", "created_at", "completed_at"]
        read_only_fields = fields


class TrainingCampaignViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    serializer_class = TrainingCampaignSerializer
    filterset_fields = ["project", "state"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return TrainingCampaign.objects.none()
        return TrainingCampaign.objects.filter(
            project_id__in=project_ids_for(self.request.user, self.request.auth)
        ).order_by("-created_at")

    @extend_schema(request=None, responses=TrainingCampaignSerializer)
    @action(detail=True, methods=["post"])
    def stop(self, request, pk=None):
        campaign = training_campaigns.stop(self.get_object())
        return Response(self.get_serializer(campaign).data)

    @extend_schema(
        request=TrainingCampaignInputSerializer, responses={201: TrainingCampaignSerializer}
    )
    def create(self, request):
        body = TrainingCampaignInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        values = dict(body.validated_data)
        project = get_object_or_404(
            Project, pk=values.pop("project"), pk__in=project_ids_for(request.user, request.auth)
        )
        try:
            with transaction.atomic():
                campaign = training_campaigns.create(project, user=request.user, **values)
                transaction.on_commit(lambda: advance.delay(str(campaign.pk)), robust=True)
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from exc
        return Response(TrainingCampaignSerializer(campaign).data, status=201)
