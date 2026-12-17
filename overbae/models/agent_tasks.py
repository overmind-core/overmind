import uuid

from django.conf import settings
from django.db import models


class AgentChat(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    request_key = models.CharField(max_length=128)
    title = models.CharField(max_length=255, default="New chat")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["project", "request_key"], name="agent_chat_key")
        ]


class AgentEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    source = models.CharField(max_length=64)
    source_id = models.CharField(max_length=255)
    fingerprint = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "source", "source_id"], name="agent_event_identity"
            )
        ]


class AgentObjective(models.Model):
    class State(models.TextChoices):
        ACTIVE = "active"
        WAITING = "waiting"
        PAUSED = "paused"
        COMPLETED = "completed"
        CANCELLED = "cancelled"

    class Outcome(models.TextChoices):
        ACHIEVED = "achieved"
        UNMET = "unmet"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    owner_membership = models.ForeignKey(
        "overbae.ProjectMembership", null=True, on_delete=models.SET_NULL
    )
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    goal = models.TextField()
    grant = models.JSONField(default=dict)
    source_bindings = models.JSONField(default=dict)
    wait_conditions = models.JSONField(default=dict)
    authority_revision = models.PositiveIntegerField(default=1)
    plan_revision = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=24, choices=State.choices, default=State.ACTIVE)
    outcome = models.CharField(max_length=16, choices=Outcome.choices, null=True)
    origin_task = models.ForeignKey(
        "AgentTask", null=True, on_delete=models.PROTECT, related_name="originated_objectives"
    )
    active_episode = models.ForeignKey(
        "AgentTask", null=True, on_delete=models.PROTECT, related_name="planning_objectives"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=["project", "state"], name="agent_objective_state")]
        constraints = [
            models.UniqueConstraint(fields=["project", "request_key"], name="agent_objective_key"),
            models.CheckConstraint(
                condition=(
                    models.Q(state="completed", outcome__in=["achieved", "unmet"])
                    & models.Q(outcome__isnull=False)
                )
                | (~models.Q(state="completed") & models.Q(outcome__isnull=True)),
                name="agent_objective_outcome",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(state__in=["completed", "cancelled"])
                    & models.Q(completed_at__isnull=False)
                )
                | (
                    ~models.Q(state__in=["completed", "cancelled"])
                    & models.Q(completed_at__isnull=True)
                ),
                name="agent_objective_completion",
            ),
        ]


class AgentTask(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    event = models.ForeignKey(AgentEvent, on_delete=models.PROTECT)
    objective_record = models.ForeignKey(
        AgentObjective, on_delete=models.PROTECT, related_name="tasks"
    )
    assignment_key = models.CharField(max_length=32, null=True)
    assignment_revision = models.PositiveIntegerField(null=True)
    chat = models.ForeignKey(AgentChat, on_delete=models.PROTECT, related_name="tasks", null=True)
    agent = models.ForeignKey("overbae.ManagedAgent", null=True, on_delete=models.PROTECT)
    parent = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="children")
    predecessors = models.ManyToManyField("self", symmetrical=False, related_name="successors")
    root = models.ForeignKey(
        "self", null=True, on_delete=models.PROTECT, related_name="descendants"
    )
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    objective = models.TextField()
    instructions = models.TextField()
    state = models.CharField(max_length=24, default="queued", db_index=True)
    version = models.PositiveIntegerField(default=0)
    trace_export_due_at = models.DateTimeField(null=True, db_index=True)
    steps = models.PositiveIntegerField(default=0)
    grant = models.JSONField(default=dict)
    workflow_snapshot = models.JSONField(default=list)
    result = models.JSONField(default=dict)
    deadline = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["project", "request_key"], name="agent_task_key"),
            models.UniqueConstraint(
                fields=["objective_record", "assignment_key", "assignment_revision"],
                condition=models.Q(assignment_key__isnull=False),
                name="agent_assignment_revision",
            ),
            models.CheckConstraint(
                condition=models.Q(assignment_key__isnull=True, assignment_revision__isnull=True)
                | models.Q(
                    assignment_key__isnull=False,
                    assignment_revision__isnull=False,
                    assignment_revision__gte=1,
                ),
                name="agent_assignment_identity",
            ),
        ]


class AgentRunQuerySet(models.QuerySet):
    def model_decisions(self):
        return self.filter(
            models.Q(call_metrics__model_call__isnull=True)
            | ~models.Q(call_metrics__model_call=False)
        )


class AgentRun(models.Model):
    objects = AgentRunQuerySet.as_manager()

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.ForeignKey(AgentTask, on_delete=models.PROTECT, related_name="runs")
    step = models.PositiveIntegerField()
    epoch = models.UUIDField(default=uuid.uuid4)
    lease_until = models.DateTimeField()
    state = models.CharField(max_length=24, default="prepared")
    call_started_at = models.DateTimeField(null=True)
    call_finished_at = models.DateTimeField(null=True)
    call_metrics = models.JSONField(default=dict, db_default={})
    packet = models.JSONField(default=dict)
    response = models.JSONField(default=dict)
    usage = models.JSONField(default=dict)
    recovery_token = models.UUIDField(null=True)
    recovery_lease_until = models.DateTimeField(null=True)
    recovery_after = models.DateTimeField(null=True, db_index=True)
    replacement_of = models.OneToOneField(
        "self", null=True, on_delete=models.PROTECT, related_name="replacement"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["task", "step"], name="agent_run_step")]


class AgentArtifact(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    owner_action = models.ForeignKey(
        "AgentAction", on_delete=models.PROTECT, related_name="artifacts"
    )
    name = models.CharField(max_length=128)
    file = models.FileField(max_length=512)
    kind = models.CharField(max_length=16)
    media_type = models.CharField(max_length=128)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveBigIntegerField()
    metadata = models.JSONField(default=dict)
    source_references = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner_action", "name"], name="agent_artifact_name")
        ]


class AgentAction(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run = models.OneToOneField(AgentRun, on_delete=models.PROTECT, related_name="action")
    operation = models.CharField(max_length=64)
    arguments = models.JSONField(default=dict)
    state = models.CharField(max_length=24, default="prepared")
    finished_at = models.DateTimeField(null=True)
    retained = models.JSONField(default=dict, db_default={})
    dispatch_snapshot = models.JSONField(default=dict)
    native_state = models.CharField(max_length=24, null=True)
    native_deadline = models.DateTimeField(null=True)
    native_next_attempt_at = models.DateTimeField(null=True, db_index=True)
    native_claim_token = models.UUIDField(null=True)
    native_lease_until = models.DateTimeField(null=True)
    native_owner = models.ForeignKey(
        "self", null=True, on_delete=models.PROTECT, related_name="native_observers"
    )
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class AgentChatMessage(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    chat = models.ForeignKey(
        AgentChat, on_delete=models.PROTECT, related_name="messages", null=True
    )
    task = models.ForeignKey(AgentTask, on_delete=models.PROTECT, related_name="messages")
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    role = models.CharField(max_length=16)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task", "request_key"], name="agent_message_key")
        ]
        ordering = ["created_at", "id"]


class AgentWake(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.ForeignKey(AgentTask, on_delete=models.CASCADE, related_name="wakes")
    request_key = models.CharField(max_length=128, unique=True)
    token = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    delivered_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)


class AgentWorkflowInvocation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.ForeignKey(AgentTask, on_delete=models.PROTECT, related_name="invocations")
    action = models.OneToOneField(AgentAction, on_delete=models.PROTECT)
    revision = models.ForeignKey("overbae.ResearchExperimentRevision", on_delete=models.PROTECT)
    parameters = models.JSONField(default=dict)
    plan = models.JSONField(default=dict)
    state = models.CharField(max_length=24, default="proposed")
    execution = models.OneToOneField(
        "overbae.ResearchAssignment", on_delete=models.PROTECT, null=True
    )
    created_at = models.DateTimeField(auto_now_add=True)


class AgentDecisionRequest(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.ForeignKey(AgentTask, on_delete=models.PROTECT, related_name="decisions")
    action = models.OneToOneField(AgentAction, on_delete=models.PROTECT)
    kind = models.CharField(max_length=16)
    version = models.PositiveIntegerField(default=1)
    state = models.CharField(max_length=16, default="pending")
    questions = models.JSONField(default=list)
    answer = models.JSONField(default=dict)
    response_key = models.CharField(max_length=128, blank=True)
    response_fingerprint = models.CharField(max_length=64, blank=True)
    answered_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    answered_at = models.DateTimeField(null=True)


class AgentTaskEvent(models.Model):
    id = models.BigAutoField(primary_key=True)
    task = models.ForeignKey(AgentTask, on_delete=models.PROTECT, related_name="activity")
    objective_record = models.ForeignKey(
        AgentObjective, on_delete=models.PROTECT, related_name="events"
    )
    objective_key = models.CharField(max_length=128, null=True)
    recipient_key = models.CharField(max_length=32, null=True)
    key = models.CharField(max_length=128)
    kind = models.CharField(max_length=32)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task", "key"], name="agent_activity_key"),
            models.UniqueConstraint(
                fields=["objective_record", "objective_key"],
                condition=models.Q(objective_key__isnull=False),
                name="agent_objective_event_key",
            ),
        ]
        indexes = [
            models.Index(
                fields=["objective_record", "recipient_key", "id"], name="agent_objective_inputs"
            )
        ]
        ordering = ["id"]


class AgentSubscription(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    agent = models.ForeignKey("overbae.ManagedAgent", null=True, on_delete=models.PROTECT)
    owner_membership = models.ForeignKey(
        "overbae.ProjectMembership", null=True, on_delete=models.SET_NULL
    )
    name = models.CharField(max_length=255)
    source = models.CharField(max_length=32)
    objective = models.TextField()
    objective_record = models.ForeignKey(
        AgentObjective, null=True, on_delete=models.PROTECT, related_name="subscriptions"
    )
    filters = models.JSONField(default=dict)
    policy = models.JSONField(default=dict)
    enabled = models.BooleanField(default=True)
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    every_seconds = models.PositiveIntegerField(null=True)
    next_at = models.DateTimeField(null=True)
    cursor = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "request_key"], name="agent_subscription_key"
            )
        ]


class AgentOccurrence(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    subscription = models.ForeignKey(
        AgentSubscription, on_delete=models.PROTECT, related_name="occurrences"
    )
    source_id = models.CharField(max_length=255)
    fingerprint = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    state = models.CharField(max_length=16, default="pending")
    task = models.ForeignKey(
        AgentTask, null=True, on_delete=models.PROTECT, related_name="occurrences"
    )
    objective_record = models.ForeignKey(
        AgentObjective, null=True, on_delete=models.PROTECT, related_name="occurrences"
    )
    input_event = models.OneToOneField(
        AgentTaskEvent, null=True, on_delete=models.PROTECT, related_name="occurrence"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["subscription", "source_id"], name="agent_occurrence_key"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(objective_record__isnull=True, input_event__isnull=True)
                    | models.Q(objective_record__isnull=False, input_event__isnull=False)
                ),
                name="agent_occurrence_input_pair",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(state__in=["admitted", "retained"])
                    | models.Q(objective_record__isnull=False, input_event__isnull=False)
                ),
                name="agent_occurrence_admitted_input",
            ),
        ]
