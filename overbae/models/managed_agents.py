import uuid

from django.conf import settings
from django.db import models


class ManagedAgent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    name = models.CharField(max_length=255)
    icon = models.TextField(default="agent")
    goal = models.TextField()
    specialty = models.CharField(max_length=24, null=True, editable=False)
    enabled = models.BooleanField(default=True)
    request_key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "request_key"], name="managed_agent_request"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(specialty__isnull=True, created_by__isnull=False)
                    | models.Q(specialty__isnull=False, created_by__isnull=True)
                ),
                name="managed_agent_role_ownership",
            ),
            models.UniqueConstraint(
                fields=["project", "specialty"], name="project_agent_specialty"
            ),
        ]


class AgentWorkflow(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent = models.ForeignKey(ManagedAgent, on_delete=models.CASCADE, related_name="workflows")
    name = models.CharField(max_length=255)
    objective = models.TextField()
    position = models.PositiveIntegerField()
    experiment = models.OneToOneField(
        "overbae.ResearchExperiment",
        on_delete=models.PROTECT,
        null=True,
        related_name="agent_workflow",
    )

    class Meta:
        ordering = ["position", "id"]


class AgentWorkflowBinding(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent = models.ForeignKey(ManagedAgent, on_delete=models.PROTECT, related_name="bindings")
    workflow = models.ForeignKey(AgentWorkflow, on_delete=models.PROTECT, related_name="bindings")
    revision = models.ForeignKey("overbae.ResearchExperimentRevision", on_delete=models.PROTECT)
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["agent", "workflow"], name="agent_workflow_binding")
        ]
