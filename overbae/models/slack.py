import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from overbae.models.connectors import EncryptedField


class SlackConnection(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.OneToOneField("overbae.Project", on_delete=models.CASCADE)
    workspace_id = models.CharField(max_length=100)
    workspace_name = models.CharField(max_length=255)
    channel_id = models.CharField(max_length=100)
    channel_name = models.CharField(max_length=255)
    webhook_url = EncryptedField()
    enabled = models.BooleanField(default=True)
    notify_completed = models.BooleanField(default=True)
    notify_failed = models.BooleanField(default=True)
    connected_at = models.DateTimeField(default=timezone.now)
    last_sent_at = models.DateTimeField(null=True)
    delivery_error = models.CharField(max_length=255, blank=True)


class SlackAuthorization(models.Model):
    state_hash = models.CharField(max_length=64, primary_key=True)
    project = models.ForeignKey("overbae.Project", on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    expires_at = models.DateTimeField()


class SlackDelivery(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey(SlackConnection, on_delete=models.CASCADE)
    activity = models.ForeignKey("overbae.Activity", null=True, on_delete=models.CASCADE)
    subscription = models.ForeignKey("SlackRunSubscription", null=True, on_delete=models.CASCADE)
    event_key = models.CharField(max_length=255)
    text = models.TextField()
    status = models.CharField(max_length=24, default="pending")
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "event_key"], name="slack_delivery_unique"
            )
        ]


class SlackRunSubscription(models.Model):
    run = models.OneToOneField("overbae.ResearchAssignment", on_delete=models.CASCADE)
    connection = models.ForeignKey(SlackConnection, on_delete=models.CASCADE)
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
