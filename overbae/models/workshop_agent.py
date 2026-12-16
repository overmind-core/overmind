import uuid

from django.conf import settings
from django.db import models


class WorkshopTask(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    dataset = models.ForeignKey("overbae.Dataset", on_delete=models.RESTRICT)
    project = models.ForeignKey("overbae.Project", on_delete=models.RESTRICT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.RESTRICT)
    request_key = models.CharField(max_length=128)
    objective = models.TextField()
    context_sources = models.JSONField(default=list)
    parent_assignment = models.ForeignKey(
        "overbae.ResearchAssignment",
        null=True,
        on_delete=models.PROTECT,
        related_name="workshop_tasks",
    )
    owner_action = models.OneToOneField(
        "overbae.AgentAction", null=True, on_delete=models.PROTECT, related_name="workshop_task"
    )
    execution_mandate = models.JSONField(default=dict)
    mandate_fingerprint = models.CharField(max_length=64, default="")
    fingerprint = models.CharField(max_length=64)
    state = models.CharField(max_length=24, default="queued", db_index=True)
    desired_state = models.CharField(max_length=24, default="running")
    preparation = models.ForeignKey(
        "overbae.DatasetPreparation", null=True, on_delete=models.RESTRICT
    )
    max_steps = models.PositiveIntegerField(default=0)
    used_tokens = models.PositiveIntegerField(default=0)
    step = models.PositiveIntegerField(default=0)
    result = models.JSONField(default=dict)
    # The sandbox this task runs code in, and the inputs already placed in it.
    workspace = models.JSONField(default=dict)
    dispatched_at = models.DateTimeField(null=True)
    dispatch_generation = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "request_key"], name="unique_workshop_task_request"
            )
        ]


class WorkshopAction(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.ForeignKey(WorkshopTask, on_delete=models.CASCADE, related_name="actions")
    sequence = models.PositiveIntegerField()
    name = models.CharField(max_length=128)
    arguments = models.JSONField(default=dict)
    fingerprint = models.CharField(max_length=64)
    state = models.CharField(max_length=24, default="intent")
    receipt = models.JSONField(default=dict)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["task", "sequence"], name="unique_workshop_action_sequence"
            )
        ]


class WorkshopChatEvent(models.Model):
    task = models.ForeignKey(WorkshopTask, on_delete=models.CASCADE, related_name="chat_events")
    key = models.CharField(max_length=180)
    message = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task", "key"], name="unique_workshop_chat_event")
        ]
