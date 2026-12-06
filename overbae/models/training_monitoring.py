import uuid

from django.conf import settings
from django.db import models


class TrainingValidationRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        "overbae.FinetuningJob", on_delete=models.CASCADE, related_name="validation_runs"
    )
    key = models.CharField(max_length=160)
    attempt = models.PositiveIntegerField()
    stream = models.CharField(max_length=32)
    step = models.PositiveIntegerField()
    state = models.CharField(max_length=24)
    policy_fingerprint = models.CharField(max_length=64)
    sample_fingerprint = models.CharField(max_length=64)
    receipt_fingerprint = models.CharField(max_length=64, blank=True)
    started_at = models.DateTimeField(null=True)
    observed_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)
    metrics = models.JSONField(default=dict)
    coverage = models.JSONField(default=dict)
    facts = models.JSONField(default=dict)
    failure = models.JSONField(default=dict)
    evidence = models.FileField(upload_to="training-monitoring/", blank=True)
    evidence_sha256 = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["job", "key"], name="training_check_key")]
        indexes = [models.Index(fields=["job", "step", "attempt"], name="training_check_step")]


class TrainingCheckpoint(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        "overbae.FinetuningJob", on_delete=models.CASCADE, related_name="retained_checkpoints"
    )
    key = models.CharField(max_length=160)
    attempt = models.PositiveIntegerField()
    step = models.PositiveIntegerField()
    state = models.CharField(max_length=24)
    identity = models.CharField(max_length=64)
    manifest = models.JSONField(default=dict)
    verification = models.JSONField(default=dict)
    metrics = models.JSONField(default=dict)
    selected = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "overbae_trainingretainedcheckpoint"
        constraints = [
            models.UniqueConstraint(fields=["job", "key"], name="training_checkpoint_key")
        ]


class TrainingReview(models.Model):
    """One look the training agent took at a run: at setup, or after a development check.
    Its decision is a choice; the change it made, if any, is a TrainingControl."""

    class Reason(models.TextChoices):
        SETUP = "setup"
        CHECK = "check"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        "overbae.FinetuningJob", on_delete=models.CASCADE, related_name="training_reviews"
    )
    reason = models.CharField(max_length=16, choices=Reason.choices)
    check_run = models.OneToOneField(
        TrainingValidationRun,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="training_review",
    )
    state = models.CharField(max_length=16, default="running")
    decision = models.CharField(max_length=32, blank=True)
    summary = models.TextField(blank=True)
    evidence = models.JSONField(default=dict)
    usage = models.JSONField(default=dict)
    error = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["job"],
                condition=models.Q(reason="setup"),
                name="training_review_one_setup",
            )
        ]


class TrainingControl(models.Model):
    """One change to a running training run, asked for by a person or by a review. The
    trainer applies it at a step boundary and reports back through the monitoring file."""

    class Author(models.TextChoices):
        PERSON = "person"
        AGENT = "agent"

    class State(models.TextChoices):
        REQUESTED = "requested"
        SENT = "sent"
        APPLIED = "applied"
        REJECTED = "rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        "overbae.FinetuningJob", on_delete=models.CASCADE, related_name="training_controls"
    )
    operation = models.CharField(max_length=32)
    arguments = models.JSONField(default=dict)
    author = models.CharField(max_length=16, choices=Author.choices)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    review = models.OneToOneField(
        TrainingReview, null=True, blank=True, on_delete=models.SET_NULL, related_name="control"
    )
    reason = models.TextField(blank=True)
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    state = models.CharField(max_length=16, choices=State.choices, default=State.REQUESTED)
    step = models.PositiveIntegerField(null=True, blank=True)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["job", "request_key"], name="training_control_request_key"
            )
        ]


class TrainingCampaign(models.Model):
    """A set of training runs on one dataset version: after each run ends, the training agent
    plans the next recipe or stops, and the campaign keeps the best run."""

    class State(models.TextChoices):
        RUNNING = "running"
        COMPLETED = "completed"
        FAILED = "failed"
        CANCELLED = "cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.CASCADE)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    # The start_finetune arguments every run shares; a run's recipe overrides them.
    arguments = models.JSONField()
    max_trials = models.PositiveSmallIntegerField()
    state = models.CharField(max_length=16, choices=State.choices, default=State.RUNNING)
    selected = models.ForeignKey(
        "overbae.FinetuningJob", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    summary = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "request_key"], name="training_campaign_request_key"
            )
        ]


class TrainingTrial(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    campaign = models.ForeignKey(TrainingCampaign, on_delete=models.CASCADE, related_name="trials")
    job = models.OneToOneField(
        "overbae.FinetuningJob", on_delete=models.CASCADE, related_name="trial"
    )
    index = models.PositiveSmallIntegerField()
    recipe = models.JSONField(default=dict)
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["index"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "index"], name="training_trial_index")
        ]
