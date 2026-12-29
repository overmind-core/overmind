"""Tables that the trace collector writes and reads. Django owns their schema only.

They name a project without a foreign key where a row lives for seconds: the constraint would
lock the project's row on every export. The other keys have no constraint either: the release
before deletes a project without the rows it does not know."""

import uuid

from django.db import models


class TelemetryInbox(models.Model):
    """One received export, kept until its rows are in the telemetry store."""

    class Kind(models.TextChoices):
        TRACES = "traces"
        METRICS = "metrics"
        LOGS = "logs"
        SCORES = "scores"
        # What a connector asks for: delete its spans, or name their capabilities again.
        FORGET = "forget"
        RELABEL = "relabel"

    id = models.BigAutoField(primary_key=True)
    project_id = models.UUIDField()
    kind = models.CharField(max_length=8, choices=Kind.choices)
    # Gzipped: OTLP protobuf for the first three kinds, JSON for the others.
    payload = models.BinaryField()
    # The size of the payload once it is unpacked.
    bytes = models.IntegerField()
    received_at_ms = models.BigIntegerField()
    attempts = models.SmallIntegerField(db_default=0)
    # Set on a row that never loads. It is passed over from then on, and kept.
    error = models.TextField(db_default="")
    # What a connector's request changed. Its caller reads it and removes the row.
    result = models.BigIntegerField(null=True)

    class Meta:
        indexes = [models.Index(fields=["project_id", "id"], name="telemetry_inbox_project")]


class TelemetryTurn(models.Model):
    """The one collector that writes the telemetry store now."""

    id = models.SmallIntegerField(primary_key=True)
    holder = models.UUIDField()
    until = models.DateTimeField()


class TraceWork(models.Model):
    """A trace to score, or a group of spans to look for signals in, once ``due_at`` is past. An
    output of an evaluation run is never due: whoever asks for its score is waiting."""

    class Kind(models.TextChoices):
        SCORE = "score"
        SIGNALS = "signals"
        OUTPUT = "output"

    pk = models.CompositePrimaryKey("kind", "project_id", "key")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    project_id = models.UUIDField()
    key = models.TextField()
    # Whoever takes the work moves this ahead, so it comes back when they stop.
    due_at = models.DateTimeField()
    held = models.BooleanField(db_default=False)
    # The first change that nobody has looked at.
    changed_at = models.DateTimeField(null=True)
    attempts = models.SmallIntegerField(db_default=0)
    state = models.JSONField(db_default={})

    class Meta:
        indexes = [
            models.Index(fields=["kind", "due_at"], name="trace_work_due"),
            models.Index(fields=["kind", "project_id", "due_at"], name="trace_work_project"),
        ]


class SignalSetting(models.Model):
    """A signal switched on or off, or given another threshold, for a project or one service."""

    project = models.ForeignKey(
        "overbae.Project",
        on_delete=models.CASCADE,
        related_name="signal_settings",
        db_constraint=False,
    )
    # Empty for every service.
    service_name = models.TextField(db_default="")
    signal_type = models.CharField(max_length=64)
    enabled = models.BooleanField()
    config = models.JSONField(db_default={})
    updated_at_ms = models.BigIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "service_name", "signal_type"], name="uniq_signal_setting"
            )
        ]


class TraceSignal(models.Model):
    """Something the built-in rules saw in a trace or a conversation."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    project = models.ForeignKey(
        "overbae.Project",
        on_delete=models.CASCADE,
        related_name="trace_signals",
        db_constraint=False,
    )
    signal_type = models.CharField(max_length=64)
    severity = models.CharField(max_length=8)
    service_name = models.TextField()
    message = models.TextField()
    details = models.JSONField()
    trace_id = models.TextField()
    conversation_id = models.TextField(null=True)
    dedupe_key = models.TextField()
    occurred_at_ms = models.BigIntegerField()
    seen_at_ms = models.BigIntegerField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["project", "dedupe_key"], name="uniq_trace_signal")
        ]
        indexes = [
            models.Index(fields=["project", "occurred_at_ms"], name="trace_signal_occurred"),
            models.Index(fields=["project", "signal_type"], name="trace_signal_type"),
        ]


class TraceMove(models.Model):
    """The move of one project's earlier trace file into the telemetry store."""

    project_id = models.UUIDField(primary_key=True)
    # When the telemetry of the last days was there. It moves before the rest.
    recent_at = models.DateTimeField(null=True)
    moved_at = models.DateTimeField(null=True)
    # When someone first asked for this project. Such projects move before the others.
    wanted_at = models.DateTimeField(null=True)
    # The counts and sums of both sides, and what differs.
    report = models.JSONField(db_default={})
    error = models.TextField(db_default="")
