from datetime import timedelta

from django.db import migrations

# workshop_agent.sandbox.UNCONFIRMED_SECONDS when this migration was written.
UNCONFIRMED_SECONDS = 4500


def expire_unconfirmed_creations(apps, schema_editor):
    """A creation intent recorded before intents carried an expiry never settles: its stop
    waits for a sandbox that may never have been made. Its task's creation stands in for the
    intent's time; production has no such intent, and staging's one was never sent."""
    WorkshopTask = apps.get_model("overbae", "WorkshopTask")
    tasks = (
        WorkshopTask.objects.using(schema_editor.connection.alias)
        .filter(workspace__creation_started=True)
        .exclude(workspace__has_key="sandbox")
        .exclude(workspace__has_key="stopped_at")
        .exclude(workspace__has_key="expires_at")
    )
    for task in tasks:
        expires = task.created_at + timedelta(seconds=UNCONFIRMED_SECONDS)
        task.workspace = {**task.workspace, "expires_at": expires.isoformat()}
        task.save(update_fields=["workspace"])


class Migration(migrations.Migration):
    dependencies = [("overbae", "0090_delete_retired_experiment_beat_tasks")]

    operations = [
        migrations.RunPython(expire_unconfirmed_creations, migrations.RunPython.noop),
    ]
