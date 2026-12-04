import uuid

from django.db import models


class TrainingProgram(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    context = models.ForeignKey("overbae.ContextSnapshot", on_delete=models.PROTECT)
    fingerprint = models.CharField(max_length=64)
    files = models.JSONField()
    manifest = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "overbae_trainingretainedprogram"
        constraints = [
            models.UniqueConstraint(
                fields=["project", "fingerprint"], name="training_program_identity"
            )
        ]


class TrainingExecution(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        "overbae.FinetuningJob", on_delete=models.PROTECT, related_name="executions"
    )
    program = models.ForeignKey(TrainingProgram, on_delete=models.PROTECT)
    context = models.ForeignKey("overbae.ContextSnapshot", on_delete=models.PROTECT)
    recovery_checkpoint = models.ForeignKey(
        "overbae.TrainingCheckpoint", on_delete=models.PROTECT, null=True
    )
    generation = models.PositiveIntegerField()
    request_key = models.CharField(max_length=128)
    request_fingerprint = models.CharField(max_length=64)
    state = models.CharField(max_length=24, default="qualified", db_index=True)
    qualification = models.JSONField()
    limits = models.JSONField()
    configuration = models.JSONField()
    revision = models.PositiveIntegerField(default=0)
    observed_sequence = models.PositiveBigIntegerField(default=0)
    monitoring = models.JSONField(default=dict)
    provider_id = models.CharField(max_length=255, blank=True)
    submission = models.JSONField(default=dict)
    cost_usd = models.DecimalField(max_digits=16, decimal_places=8, null=True)
    started_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["job", "generation"], name="training_execution_generation"
            ),
            models.UniqueConstraint(
                fields=["job", "request_key"], name="training_execution_request"
            ),
        ]


class TrainingControl(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    execution = models.ForeignKey(
        TrainingExecution, on_delete=models.PROTECT, related_name="controls"
    )
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    operation = models.CharField(max_length=32)
    arguments = models.JSONField(default=dict)
    expected_revision = models.PositiveIntegerField()
    origin = models.CharField(max_length=16)
    reason = models.TextField()
    state = models.CharField(max_length=24, default="requested")
    receipt = models.JSONField(default=dict)
    verification = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    acknowledged_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["execution", "request_key"], name="training_control_request"
            )
        ]


class TrainingObservation(models.Model):
    execution = models.ForeignKey(
        TrainingExecution, on_delete=models.PROTECT, related_name="observations"
    )
    sequence = models.PositiveBigIntegerField()
    kind = models.CharField(max_length=32)
    step = models.PositiveBigIntegerField(null=True)
    fingerprint = models.CharField(max_length=64)
    payload = models.JSONField()
    observed_at = models.DateTimeField()
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["execution", "sequence"], name="training_observation_sequence"
            )
        ]


class TrainingAgentRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        "overbae.FinetuningJob", on_delete=models.PROTECT, related_name="agent_runs"
    )
    execution = models.ForeignKey(TrainingExecution, on_delete=models.PROTECT, null=True)
    context = models.ForeignKey("overbae.ContextSnapshot", on_delete=models.PROTECT)
    request_key = models.CharField(max_length=128)
    reason = models.CharField(max_length=32)
    state = models.CharField(max_length=24, default="queued", db_index=True)
    input = models.JSONField()
    result = models.JSONField(default=dict)
    usage = models.JSONField(default=dict)
    model = models.CharField(max_length=128, blank=True)
    error = models.TextField(blank=True)
    lease = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["job", "request_key"], name="training_agent_request")
        ]
