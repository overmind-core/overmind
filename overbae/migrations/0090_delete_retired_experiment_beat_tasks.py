from django.db import migrations

# Main's experiment tasks left with the research experiments; the database scheduler kept
# their rows, so beat still sends them and the control worker rejects each as unregistered.
RETIRED_TASKS = (
    "overbae.tasks.experiments.fire_triggers",
    "overbae.tasks.experiments.reconcile",
)


def delete_retired_beat_tasks(apps, schema_editor):
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.using(schema_editor.connection.alias).filter(
        task__in=RETIRED_TASKS
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0089_research_trigger_spend_cap"),
        ("django_celery_beat", "0001_initial"),
    ]

    operations = [migrations.RunPython(delete_retired_beat_tasks, migrations.RunPython.noop)]
