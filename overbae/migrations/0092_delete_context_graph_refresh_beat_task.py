from django.db import migrations

# The context graph is brought up to date by the reads that use it; the database scheduler
# kept the periodic refresh's row, so beat would still send it to a task that is gone.
RETIRED_TASKS = ("overbae.tasks.context_graph.refresh_projects",)


def delete_retired_beat_tasks(apps, schema_editor):
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.using(schema_editor.connection.alias).filter(
        task__in=RETIRED_TASKS
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0091_expire_unconfirmed_workshop_sandboxes"),
        ("django_celery_beat", "0001_initial"),
    ]

    operations = [migrations.RunPython(delete_retired_beat_tasks, migrations.RunPython.noop)]
