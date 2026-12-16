import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from overbae.models.connectors import EncryptedField


class McpConnection(models.Model):
    """A project-scoped remote MCP server the agent can call."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        "overbae.Project", on_delete=models.CASCADE, related_name="mcp_connections"
    )
    name = models.CharField(max_length=40)
    endpoint = models.CharField(max_length=512)
    token = EncryptedField()
    refresh_token = EncryptedField(blank=True, default="")
    oauth_client_id = models.CharField(max_length=255, blank=True, default="")
    oauth_client_secret = EncryptedField(blank=True, default="")
    token_expires_at = models.DateTimeField(null=True, blank=True)
    tools = models.JSONField(default=list, blank=True)
    enabled = models.BooleanField(default=True)
    disabled_tools = models.JSONField(default=list, blank=True)
    connected_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["project", "name"], name="mcp_connection_project_name")
        ]

    def __str__(self) -> str:
        return f"{self.name} — {self.project_id}"


class McpAuthorization(models.Model):
    state_hash = models.CharField(max_length=64, primary_key=True)
    project = models.ForeignKey("overbae.Project", on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    provider = models.CharField(max_length=40)
    code_verifier = EncryptedField()
    client_id = models.CharField(max_length=255)
    client_secret = EncryptedField()
    redirect_uri = models.CharField(max_length=512)
    expires_at = models.DateTimeField()
