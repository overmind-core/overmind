import uuid

from django.db import models


class ContextGraph(models.Model):
    project = models.OneToOneField("overbae.Project", primary_key=True, on_delete=models.CASCADE)
    generation = models.PositiveBigIntegerField(default=0)
    coverage = models.JSONField(default=dict)
    started_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)


class ContextNode(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.CASCADE)
    kind = models.CharField(max_length=48)
    object_id = models.CharField(max_length=255)
    label = models.CharField(max_length=512)
    fingerprint = models.CharField(max_length=64)
    facts = models.JSONField(default=dict)
    exposure = models.CharField(max_length=24, default="metadata")
    generation = models.PositiveBigIntegerField()
    observed_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "kind", "object_id"], name="context_node_identity"
            )
        ]
        indexes = [models.Index(fields=["project", "generation"], name="context_node_generation")]


class ContextEdge(models.Model):
    project = models.ForeignKey("overbae.Project", on_delete=models.CASCADE)
    source = models.ForeignKey(ContextNode, on_delete=models.CASCADE, related_name="outgoing")
    target = models.ForeignKey(ContextNode, on_delete=models.CASCADE, related_name="incoming")
    relationship = models.CharField(max_length=64)
    evidence = models.CharField(max_length=24, default="declared")
    generation = models.PositiveBigIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "target", "relationship"], name="context_edge_identity"
            )
        ]
        indexes = [models.Index(fields=["project", "generation"], name="context_edge_generation")]


class ContextSnapshot(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.PROTECT)
    request_key = models.CharField(max_length=128)
    request_fingerprint = models.CharField(max_length=64)
    purpose = models.CharField(max_length=32)
    roots = models.JSONField(default=list)
    manifest = models.JSONField()
    fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "request_key"], name="context_snapshot_request"
            )
        ]
