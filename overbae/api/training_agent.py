from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.response import Response

from modal_shared import training_control
from overbae.api.scoping import project_ids_for
from overbae.models import TrainingCampaign, TrainingControl, TrainingReview
from overbae.services import training_campaigns


class TrainingReviewSerializer(serializers.ModelSerializer):
    step = serializers.IntegerField(source="check_run.step", allow_null=True, default=None)

    class Meta:
        model = TrainingReview
        fields = [
            "id",
            "reason",
            "step",
            "state",
            "decision",
            "summary",
            "error",
            "created_at",
            "completed_at",
        ]


class TrainingControlSerializer(serializers.ModelSerializer):
    user_email = serializers.EmailField(source="user.email", allow_null=True, default=None)

    class Meta:
        model = TrainingControl
        fields = [
            "id",
            "operation",
            "arguments",
            "author",
            "user_email",
            "reason",
            "state",
            "step",
            "result",
            "created_at",
            "resolved_at",
        ]


class TrainingControlRequestSerializer(serializers.Serializer):
    operation = serializers.ChoiceField(choices=list(training_control.OPERATIONS))
    arguments = serializers.DictField(required=False, default=dict)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=1200, default="")
    request_key = serializers.CharField(max_length=128)


class TrainingLimitsSerializer(serializers.Serializer):
    max_seconds = serializers.IntegerField()
    max_cost_usd = serializers.FloatField(allow_null=True)
    max_reviews = serializers.IntegerField()
    max_interventions = serializers.IntegerField()
    learning_rate = serializers.ListField(child=serializers.FloatField())
    clip_norm = serializers.ListField(child=serializers.FloatField())


class RetainedCheckpointSerializer(serializers.Serializer):
    step = serializers.IntegerField()
    eval_loss = serializers.FloatField(allow_null=True)
    selected = serializers.BooleanField()


class TrainingAgentSerializer(serializers.Serializer):
    supervision_enabled = serializers.BooleanField()
    supervision_unavailable = serializers.CharField(allow_null=True)
    limits = TrainingLimitsSerializer(allow_null=True)
    unavailable = serializers.CharField(allow_null=True)
    learning_rate = serializers.FloatField(allow_null=True)
    clip_norm = serializers.FloatField(allow_null=True)
    checkpoints = RetainedCheckpointSerializer(many=True)
    reviews = TrainingReviewSerializer(many=True)
    controls = TrainingControlSerializer(many=True)


class TrainingSupervisionRequestSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()


class TrainingTrialSerializer(serializers.Serializer):
    index = serializers.IntegerField()
    job = serializers.UUIDField()
    status = serializers.CharField()
    recipe = serializers.DictField()
    reason = serializers.CharField(allow_blank=True)
    best_development_loss = serializers.FloatField(allow_null=True)


class TrainingCampaignSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    state = serializers.CharField()
    max_trials = serializers.IntegerField()
    selected_job = serializers.UUIDField(allow_null=True)
    summary = serializers.CharField(allow_blank=True)
    trials = TrainingTrialSerializer(many=True)
    created_at = serializers.DateTimeField()
    completed_at = serializers.DateTimeField(allow_null=True)


class TrainingCampaignViewSet(viewsets.GenericViewSet):
    lookup_field = "id"

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return TrainingCampaign.objects.none()
        return TrainingCampaign.objects.filter(
            project_id__in=project_ids_for(self.request.user, self.request.auth)
        )

    @extend_schema(responses=TrainingCampaignSerializer)
    def retrieve(self, request, id=None):
        return Response(
            TrainingCampaignSerializer(training_campaigns.describe(self.get_object())).data
        )
