import uuid

from django.conf import settings
from django.db import models


class ExperimentAsset(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    kind = models.CharField(max_length=24)
    name = models.CharField(max_length=255)
    definition = models.JSONField()
    fingerprint = models.CharField(max_length=64)
    request_fingerprint = models.CharField(max_length=64)
    request_key = models.CharField(max_length=128)
    parent = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["project", "request_key"], name="experiment_asset_key")
        ]


class PredictionSet(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    candidate = models.ForeignKey(ExperimentAsset, on_delete=models.PROTECT)
    cell = models.ForeignKey("overbae.Cell", on_delete=models.PROTECT)
    assignment = models.ForeignKey(
        "overbae.ResearchAssignment", null=True, on_delete=models.PROTECT
    )
    fingerprint = models.CharField(max_length=64)
    request_key = models.CharField(max_length=128)
    state = models.CharField(max_length=24, default="pending", db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["project", "request_key"], name="prediction_set_key")
        ]


class PredictionRow(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    prediction_set = models.ForeignKey(PredictionSet, on_delete=models.PROTECT, related_name="rows")
    index = models.PositiveIntegerField()
    input = models.JSONField()
    input_digest = models.CharField(max_length=64)
    state = models.CharField(max_length=24, default="pending")
    output = models.JSONField(null=True)
    trace = models.JSONField(default=dict)
    usage = models.JSONField(default=dict)
    error = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["prediction_set", "index"], name="prediction_row_identity"
            )
        ]


class PredictionAttempt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    row = models.ForeignKey(PredictionRow, on_delete=models.PROTECT, related_name="attempts")
    state = models.CharField(max_length=24, default="running")
    receipt = models.JSONField(default=dict)
    output = models.JSONField(null=True)
    trace = models.JSONField(default=dict)
    usage = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True)


class PredictionEvaluation(models.Model):
    assignment = models.ForeignKey("overbae.ResearchAssignment", on_delete=models.PROTECT)
    prediction_set = models.ForeignKey(
        PredictionSet, on_delete=models.PROTECT, related_name="evaluations"
    )
    suite = models.ForeignKey(ExperimentAsset, on_delete=models.PROTECT)
    run = models.OneToOneField("overbae.EvalRun", on_delete=models.PROTECT)
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["prediction_set", "request_key"], name="prediction_evaluation_key"
            )
        ]


class ComponentExecution(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    action = models.OneToOneField("overbae.ResearchAction", on_delete=models.PROTECT)
    component = models.ForeignKey(ExperimentAsset, on_delete=models.PROTECT)
    request = models.JSONField()
    state = models.CharField(max_length=24, default="queued", db_index=True)
    receipt = models.JSONField(default=dict)
    outputs = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    dispatched_at = models.DateTimeField(null=True)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)
