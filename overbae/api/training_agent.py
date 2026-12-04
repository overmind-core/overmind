from rest_framework import serializers

from modal_shared import training_control
from overbae.models import TrainingControl, TrainingReview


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
    max_cost_usd = serializers.FloatField()
    max_reviews = serializers.IntegerField()
    max_interventions = serializers.IntegerField()
    learning_rate = serializers.ListField(child=serializers.FloatField())
    clip_norm = serializers.ListField(child=serializers.FloatField())


class RetainedCheckpointSerializer(serializers.Serializer):
    step = serializers.IntegerField()
    eval_loss = serializers.FloatField(allow_null=True)
    selected = serializers.BooleanField()


class TrainingAgentSerializer(serializers.Serializer):
    limits = TrainingLimitsSerializer(allow_null=True)
    unavailable = serializers.CharField(allow_null=True)
    learning_rate = serializers.FloatField(allow_null=True)
    clip_norm = serializers.FloatField(allow_null=True)
    checkpoints = RetainedCheckpointSerializer(many=True)
    reviews = TrainingReviewSerializer(many=True)
    controls = TrainingControlSerializer(many=True)
