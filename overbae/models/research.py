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
    icon = models.TextField(default="agent")
    objective = models.TextField()
    version = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    scientific_lock = models.JSONField(default=dict)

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


class ResearchAssignmentQuerySet(models.QuerySet):
    def independent(self):
        return (
            self.filter(experiment_revision__isnull=True)
            .filter(
                models.Q(execution_mandate__experiment__isnull=True)
                | models.Q(execution_mandate__experiment=None)
            )
            .filter(
                models.Q(specification__task__isnull=True)
                | ~models.Q(specification__task__has_key="flow_run")
            )
            .exclude(
                specification__contains={"task": {"operator": True}},
                specification__task__has_key="experiment",
            )
        )


class ResearchAssignment(models.Model):
    objects = ResearchAssignmentQuerySet.as_manager()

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
    execution_mandate = models.JSONField(default=dict)
    mandate_fingerprint = models.CharField(max_length=64, default="")
    state = models.CharField(max_length=24, default="running", db_index=True)
    result = models.JSONField(default=dict)
    deadline = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)
    cleanup_completed_at = models.DateTimeField(null=True, db_index=True)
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
    sdk_conversation_id = models.UUIDField(null=True, unique=True)
    sdk_release = models.CharField(max_length=128, blank=True)
    execution_epoch = models.PositiveBigIntegerField(default=0)
    checkpoint_manifest = models.JSONField(default=dict)
    projected_event_sequence = models.PositiveBigIntegerField(default=0)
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
    report = models.JSONField(default=dict)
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
    variant_key = models.CharField(max_length=100, blank=True)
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
        indexes = [
            models.Index(
                models.F("agent"),
                models.F("arguments__request__tools_fingerprint"),
                condition=models.Q(arguments__request__has_key="tool_definitions"),
                name="research_request_schema_idx",
            )
        ]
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
    sdk_event_id = models.CharField(max_length=128, null=True)
    sdk_sequence = models.PositiveBigIntegerField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["agent", "sdk_event_id"],
                condition=models.Q(sdk_event_id__isnull=False),
                name="research_sdk_event_identity",
            ),
            models.UniqueConstraint(
                fields=["agent", "sdk_sequence"],
                condition=models.Q(sdk_sequence__isnull=False),
                name="research_sdk_event_sequence",
            ),
        ]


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
    sdk_event_id = models.CharField(max_length=128, null=True)
    delivered_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["experiment", "request_key"], name="research_experiment_message_key"
            )
        ]


class ResearchExperimentTrigger(models.Model):
    class Kind(models.TextChoices):
        SCHEDULE = "schedule"
        FAILING_TRACES = "failing_traces"
        DATASET = "dataset"
        API = "api"
        INTEGRATION = "integration"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    experiment = models.ForeignKey(
        ResearchExperiment, on_delete=models.PROTECT, related_name="triggers"
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    kind = models.CharField(max_length=24, choices=Kind.choices)
    instruction = models.TextField()
    # A schedule's interval; for failing traces, the window counted and the wait after a send.
    every_hours = models.PositiveIntegerField(null=True)
    capability = models.ForeignKey(
        "overbae.Capability", null=True, on_delete=models.PROTECT, related_name="+"
    )
    threshold = models.PositiveIntegerField(null=True)
    max_sends = models.PositiveIntegerField(null=True)
    # Unattended work stops once the credits the ledger charged to the experiment's runs since
    # the trigger was made reach this.
    max_spend_credits = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    version = models.PositiveIntegerField(default=1)
    target = models.CharField(max_length=24, default="investigate")
    configuration = models.JSONField(default=dict)
    source_state = models.JSONField(default=dict)
    disabled_at = models.DateTimeField(null=True)
    sends = models.PositiveIntegerField(default=0)
    enabled = models.BooleanField(default=True)
    next_at = models.DateTimeField()
    last_sent_at = models.DateTimeField(null=True)
    # Why it last did not send, or why it ended; empty after a send.
    note = models.CharField(max_length=160, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["experiment", "request_key"], name="research_experiment_trigger_key"
            )
        ]
        indexes = [
            models.Index(
                fields=["next_at"],
                condition=models.Q(enabled=True),
                name="research_trigger_due_idx",
            )
        ]


class ResearchTriggerEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    experiment = models.ForeignKey(ResearchExperiment, null=True, on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    source_kind = models.CharField(max_length=24)
    source_id = models.CharField(max_length=128)
    source_version = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    payload = models.JSONField()
    request_key = models.CharField(max_length=100, null=True)
    request_fingerprint = models.CharField(max_length=64, null=True)
    occurred_at = models.DateTimeField()
    received_at = models.DateTimeField(auto_now_add=True)
    matched_at = models.DateTimeField(null=True)
    duplicate_deliveries = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "source_kind", "source_id", "source_version"],
                name="research_trigger_source_event",
            ),
            models.UniqueConstraint(
                fields=["project", "created_by", "request_key"],
                condition=models.Q(request_key__isnull=False),
                name="research_trigger_event_request",
            ),
        ]
        indexes = [
            models.Index(
                fields=["received_at", "id"],
                condition=models.Q(matched_at__isnull=True, source_kind="api"),
                name="research_event_unmatched",
            )
        ]


class ResearchTriggerFire(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    trigger = models.ForeignKey(
        ResearchExperimentTrigger, on_delete=models.PROTECT, related_name="fires"
    )
    event = models.ForeignKey(
        ResearchTriggerEvent, null=True, on_delete=models.PROTECT, related_name="fires"
    )
    occurrence_key = models.CharField(max_length=128)
    trigger_version = models.PositiveIntegerField()
    trigger_snapshot = models.JSONField()
    evidence = models.JSONField(default=dict)
    evidence_comparison = models.JSONField(default=dict)
    fingerprint = models.CharField(max_length=64)
    state = models.CharField(max_length=24, default="pending")
    reason_code = models.CharField(max_length=64, blank=True)
    assignment = models.ForeignKey(
        ResearchAssignment, null=True, on_delete=models.PROTECT, related_name="trigger_fires"
    )
    request_key = models.CharField(max_length=100)
    received_at = models.DateTimeField(auto_now_add=True)
    next_attempt_at = models.DateTimeField()
    admitted_at = models.DateTimeField(null=True)
    settled_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["trigger", "occurrence_key"], name="research_trigger_occurrence"
            )
        ]
        indexes = [
            models.Index(fields=["state", "next_attempt_at", "id"], name="research_fire_due"),
            models.Index(
                fields=["trigger", "trigger_version", "event"], name="research_fire_subscription"
            ),
        ]


class ResearchTriggerMutation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    experiment = models.ForeignKey(ResearchExperiment, on_delete=models.PROTECT)
    trigger = models.ForeignKey(
        ResearchExperimentTrigger, on_delete=models.PROTECT, related_name="mutations"
    )
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    operation = models.CharField(max_length=24)
    input_schema = models.CharField(max_length=32)
    canonical_input = models.JSONField()
    expected_version = models.PositiveIntegerField(null=True)
    resulting_version = models.PositiveIntegerField()
    response = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["experiment", "request_key"], name="research_trigger_mutation_key"
            )
        ]


class ResearchTriggerScan(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    trigger = models.ForeignKey(
        ResearchExperimentTrigger, on_delete=models.PROTECT, related_name="scans"
    )
    version = models.PositiveIntegerField()
    since = models.DateTimeField()
    until = models.DateTimeField()
    cursor = models.CharField(max_length=16, null=True)
    state = models.CharField(max_length=16, default="building")
    total = models.PositiveIntegerField(default=0)
    evaluated = models.PositiveIntegerField(default=0)
    failing = models.PositiveIntegerField(default=0)
    pages = models.PositiveIntegerField(default=0)
    fingerprint = models.CharField(max_length=64, blank=True)
    measurement_fingerprint = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["trigger"],
                condition=models.Q(state="building"),
                name="research_trigger_active_scan",
            )
        ]


class ResearchTriggerScanPage(models.Model):
    scan = models.ForeignKey(ResearchTriggerScan, on_delete=models.CASCADE, related_name="chunks")
    ordinal = models.PositiveIntegerField()
    entries = models.JSONField(default=dict)
    fingerprint = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["scan", "ordinal"], name="research_trigger_scan_page")
        ]
