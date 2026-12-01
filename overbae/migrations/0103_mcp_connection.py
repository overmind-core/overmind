import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

import overbae.models.connectors


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0102_retain_provided_eval_mode"),
    ]

    operations = [
        migrations.CreateModel(
            name="McpConnection",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("name", models.CharField(max_length=40)),
                ("endpoint", models.CharField(max_length=512)),
                ("token", overbae.models.connectors.EncryptedField()),
                ("tools", models.JSONField(blank=True, default=list)),
                ("connected_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="mcp_connections",
                        to="overbae.project",
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="mcpconnection",
            constraint=models.UniqueConstraint(
                fields=("project", "name"), name="mcp_connection_project_name"
            ),
        ),
    ]
