import uuid

from django.conf import settings
from django.db import models


class ResearchExperiment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    name = models.CharField(max_length=255)
    objective = models.TextField()
    version = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "request_key"], name="research_experiment_key"
            )
        ]


class ResearchExperimentRevision(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    experiment = models.ForeignKey(
        ResearchExperiment, on_delete=models.PROTECT, related_name="revisions"
    )
    number = models.PositiveIntegerField()
    document = models.JSONField()
    fingerprint = models.CharField(max_length=64)
    request_key = models.CharField(max_length=128)
    note = models.CharField(max_length=2000, blank=True)
    agent = models.ForeignKey("ResearchAgent", on_delete=models.PROTECT, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["experiment", "number"], name="research_experiment_revision"
            ),
            models.UniqueConstraint(
                fields=["experiment", "request_key"], name="research_experiment_revision_key"
            ),
        ]


class ResearchAssignment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    capability = models.ForeignKey("overbae.Capability", on_delete=models.PROTECT, null=True)
    context = models.ForeignKey("overbae.ContextSnapshot", on_delete=models.PROTECT)
    experiment_revision = models.ForeignKey(
        ResearchExperimentRevision, on_delete=models.PROTECT, null=True, related_name="runs"
    )
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    specification = models.JSONField()
    state = models.CharField(max_length=24, default="running", db_index=True)
    result = models.JSONField(default=dict)
    deadline = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)
    trace_context = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "request_key"], name="research_assignment_key"
            )
        ]


class ResearchAgent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    assignment = models.ForeignKey(
        ResearchAssignment, on_delete=models.PROTECT, related_name="agents"
    )
    parent = models.ForeignKey("self", on_delete=models.PROTECT, null=True, related_name="children")
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    task = models.TextField()
    role = models.CharField(max_length=24, default="research")
    work_order = models.JSONField(default=dict)
    inbox_after = models.PositiveBigIntegerField(default=0)
    observed_generation = models.PositiveBigIntegerField(default=0)
    model = models.CharField(max_length=128)
    state = models.CharField(max_length=24, default="ready", db_index=True)
    messages = models.JSONField(default=list)
    notes = models.TextField(blank=True)
    workspace = models.JSONField(default=dict)
    result = models.JSONField(default=dict)
    wake = models.JSONField(default=dict)
    lease = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["assignment", "request_key"], name="research_agent_key")
        ]


class ExperimentExecution(models.Model):
    assignment = models.OneToOneField(
        ResearchAssignment, primary_key=True, on_delete=models.PROTECT, related_name="execution"
    )
    revision = models.ForeignKey(ResearchExperimentRevision, on_delete=models.PROTECT)
    document = models.JSONField()
    parameters = models.JSONField(default=dict)
    fingerprint = models.CharField(max_length=64)
    engine_version = models.PositiveIntegerField(default=1)
    lease = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)


class ExperimentNodeExecution(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    execution = models.ForeignKey(
        ExperimentExecution, on_delete=models.PROTECT, related_name="nodes"
    )
    scope = models.ForeignKey("ExperimentScope", on_delete=models.PROTECT, related_name="nodes")
    node = models.CharField(max_length=100)
    identity = models.CharField(max_length=64)
    attempt = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=24, default="pending")
    inputs = models.JSONField(default=dict)
    outputs = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    action = models.OneToOneField("ResearchAction", on_delete=models.PROTECT, null=True)
    reused_from = models.ForeignKey("self", on_delete=models.PROTECT, null=True)
    started_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["scope", "node", "attempt"], name="experiment_node_attempt"
            )
        ]


class ExperimentScope(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    execution = models.ForeignKey(
        ExperimentExecution, on_delete=models.PROTECT, related_name="scopes"
    )
    parent = models.ForeignKey(
        ExperimentNodeExecution, on_delete=models.PROTECT, null=True, related_name="scopes"
    )
    index = models.PositiveIntegerField(default=0)
    document = models.JSONField()
    parameters = models.JSONField(default=dict)
    state = models.CharField(max_length=24, default="running")
    outputs = models.JSONField(default=dict)
    error = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["parent", "index"], name="experiment_scope_iteration")
        ]


class ResearchAction(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent = models.ForeignKey(ResearchAgent, on_delete=models.PROTECT, related_name="actions")
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    tool = models.CharField(max_length=80)
    arguments = models.JSONField(default=dict)
    experiment_revision = models.ForeignKey(
        ResearchExperimentRevision, on_delete=models.PROTECT, null=True, related_name="actions"
    )
    experiment_node = models.CharField(max_length=100, blank=True)
    experiment_inputs = models.JSONField(default=dict)
    experiment_outputs = models.JSONField(default=dict)
    state = models.CharField(max_length=24, default="pending", db_index=True)
    result = models.JSONField(default=dict)
    usage = models.JSONField(default=dict)
    trace_context = models.JSONField(default=dict)
    reservation_usd = models.DecimalField(max_digits=16, decimal_places=8, default=0)
    cost_usd = models.DecimalField(max_digits=16, decimal_places=8, null=True)
    started_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["agent", "request_key"], name="research_action_key")
        ]


class ResearchArtifact(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    assignment = models.ForeignKey(
        ResearchAssignment, on_delete=models.PROTECT, related_name="artifacts"
    )
    agent = models.ForeignKey(ResearchAgent, on_delete=models.PROTECT)
    action = models.OneToOneField(ResearchAction, on_delete=models.PROTECT)
    kind = models.CharField(max_length=32)
    title = models.CharField(max_length=255)
    file = models.FileField(upload_to="research/artifacts/")
    sha256 = models.CharField(max_length=64)
    size = models.PositiveBigIntegerField()
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class ResearchEvent(models.Model):
    assignment = models.ForeignKey(
        ResearchAssignment, on_delete=models.PROTECT, related_name="events"
    )
    agent = models.ForeignKey(ResearchAgent, on_delete=models.PROTECT, null=True)
    kind = models.CharField(max_length=32)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class ResearchWake(models.Model):
    assignment = models.OneToOneField(
        ResearchAssignment, on_delete=models.CASCADE, primary_key=True
    )
    generation = models.PositiveBigIntegerField(default=0)
    delivered_generation = models.PositiveBigIntegerField(default=0)


class ResearchExperimentMessage(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    experiment = models.ForeignKey(
        ResearchExperiment, on_delete=models.PROTECT, related_name="messages"
    )
    assignment = models.ForeignKey(
        ResearchAssignment, on_delete=models.PROTECT, related_name="user_messages"
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    text = models.TextField()
    state = models.CharField(max_length=24, default="pending")
    revision = models.PositiveIntegerField(default=0)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["experiment", "request_key"], name="research_experiment_message_key"
            )
        ]
