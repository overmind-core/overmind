import uuid

from django.conf import settings
from django.db import models


class TrainingCampaign(models.Model):
    research_assignment = models.ForeignKey(
        "overbae.ResearchAssignment", on_delete=models.PROTECT, null=True, related_name="campaigns"
    )
    decision_owner = models.CharField(
        max_length=16, choices=[("planner", "planner"), ("research", "research")], default="planner"
    )
    decision_agent = models.ForeignKey("overbae.ResearchAgent", on_delete=models.PROTECT, null=True)
    planner_dispatch = models.JSONField(default=dict)
    authority_preflight = models.JSONField(default=dict)
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    context = models.ForeignKey("overbae.ContextSnapshot", on_delete=models.PROTECT)
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    specification = models.JSONField()
    runtime = models.JSONField()
    result = models.JSONField(default=dict)
    knowledge = models.JSONField(default=dict)
    final_cell = models.ForeignKey("overbae.Cell", on_delete=models.PROTECT, null=True)
    evaluation = models.ForeignKey(
        "overbae.NativeEvaluationPlan", on_delete=models.PROTECT, null=True
    )
    state = models.CharField(max_length=24, default="running", db_index=True)
    selected_trial = models.ForeignKey(
        "TrainingTrial", on_delete=models.PROTECT, null=True, related_name="selections"
    )
    deadline = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "request_key"], name="training_campaign_key"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(decision_owner="planner", decision_agent__isnull=True)
                    | models.Q(decision_owner="research", decision_agent__isnull=False)
                ),
                name="campaign_scientific_owner",
            ),
        ]


class TrainingTrial(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    campaign = models.ForeignKey(TrainingCampaign, on_delete=models.PROTECT, related_name="trials")
    job = models.OneToOneField(
        "overbae.FinetuningJob", on_delete=models.PROTECT, related_name="trial"
    )
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    proposal = models.JSONField()
    reservation_usd = models.DecimalField(max_digits=16, decimal_places=8)
    settled_cost_usd = models.DecimalField(max_digits=16, decimal_places=8, null=True)
    cost_receipt = models.JSONField(default=dict)
    investigation = models.ForeignKey(
        "TrainingInvestigation", on_delete=models.PROTECT, null=True, related_name="trials"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["campaign", "request_key"], name="training_trial_key")
        ]


class TrainingCampaignDecision(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    campaign = models.ForeignKey(
        TrainingCampaign, on_delete=models.PROTECT, related_name="decisions"
    )
    revision = models.PositiveIntegerField()
    state = models.CharField(max_length=24, default="running")
    lease = models.UUIDField(default=uuid.uuid4)
    lease_expires_at = models.DateTimeField()
    input = models.JSONField()
    result = models.JSONField(default=dict)
    usage = models.JSONField(default=dict)
    reservation_usd = models.DecimalField(max_digits=16, decimal_places=8)
    model = models.CharField(max_length=128)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["campaign", "revision"], name="training_campaign_revision"
            )
        ]


class TrainingInvestigation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    campaign = models.ForeignKey(
        TrainingCampaign, on_delete=models.PROTECT, related_name="investigations"
    )
    request_key = models.CharField(max_length=128)
    hypothesis = models.JSONField()
    evidence = models.JSONField(default=list)
    state = models.CharField(max_length=24, default="open")
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["campaign", "request_key"], name="training_investigation_key"
            )
        ]
