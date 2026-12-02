import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

# A running turn that has not moved for this long was lost with its worker.
STALE = timedelta(minutes=15)


class ThreadQuerySet(models.QuerySet):
    def moving(self):
        """Threads whose turn runs and still moves."""
        return self.filter(
            state=AssistantThread.State.RUNNING, updated_at__gt=timezone.now() - STALE
        )


class AssistantThread(models.Model):
    """An experiment's conversation, shared by the project's members. The event log is the
    record: no process holds state between turns. ``dataset`` is unused since every
    conversation became an experiment's; a later migration drops it."""

    class State(models.TextChoices):
        IDLE = "idle"
        RUNNING = "running"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.CASCADE)
    objects = ThreadQuerySet.as_manager()
    dataset = models.OneToOneField(
        "overbae.Dataset", on_delete=models.CASCADE, null=True, related_name="assistant_thread"
    )
    experiment = models.OneToOneField(
        "overbae.Experiment", on_delete=models.CASCADE, null=True, related_name="assistant_thread"
    )
    state = models.CharField(max_length=16, choices=State, default=State.IDLE)
    # Counts turns. A turn writes only while it is the newest, so a turn that was taken
    # for dead cannot write under the one that followed it.
    turn = models.PositiveIntegerField(default=0)
    stop_requested = models.BooleanField(default=False)
    # A running turn moves this at every step: a turn that stopped moving was interrupted.
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(dataset__isnull=True) ^ models.Q(experiment__isnull=True),
                name="assistant_thread_one_subject",
            )
        ]


class AssistantEvent(models.Model):
    class Kind(models.TextChoices):
        USER = "user"
        ASSISTANT = "assistant"
        TOOL_RESULT = "tool_result"
        STATUS = "status"
        # Replaces everything up to ``through`` in what the model reads; the log keeps it all.
        SUMMARY = "summary"

    # The unique constraint is the index on ``thread``.
    thread = models.ForeignKey(
        AssistantThread, on_delete=models.CASCADE, related_name="events", db_index=False
    )
    sequence = models.PositiveIntegerField()
    kind = models.CharField(max_length=16, choices=Kind)
    # What the model reads.
    payload = models.JSONField()
    # The result document a ``present`` call shows. The model never reads it, and it can
    # hold thousands of rows.
    presentation = models.JSONField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["thread", "sequence"], name="assistant_event_sequence_unique"
            )
        ]
        ordering = ["sequence"]


class AssistantInput(models.Model):
    """A message the user sent, or a notice the platform sent for them: a run that ended
    or a trigger that fired. It stays editable in the queue until a turn reads it."""

    class State(models.TextChoices):
        QUEUED = "queued"
        DELIVERED = "delivered"
        REMOVED = "removed"

    class Origin(models.TextChoices):
        USER = "user"
        RUN = "run"
        TRIGGER = "trigger"
        # A turn reached its time limit with work left; this input starts the next one.
        CONTINUE = "continue"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    thread = models.ForeignKey(
        AssistantThread, on_delete=models.CASCADE, related_name="inputs", db_index=False
    )
    # The sender pays for the model calls the message starts, and tools act with the
    # sender's project access.
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    request_key = models.CharField(max_length=128)
    text = models.TextField()
    # Dataset versions the message refers to, as cell ids.
    cells = models.JSONField(default=list)
    # The answer to a Question or Choices: {"call", "id", "values"}, where ``call`` is the
    # tool call that showed it.
    interaction = models.JSONField(null=True)
    origin = models.CharField(max_length=16, choices=Origin, default=Origin.USER)
    state = models.CharField(max_length=16, choices=State, default=State.QUEUED)
    # Read at the running turn's next model call instead of after the turn.
    urgent = models.BooleanField(default=False)
    position = models.PositiveIntegerField()
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["thread", "request_key"], name="assistant_input_request_unique"
            )
        ]
        ordering = ["position"]
