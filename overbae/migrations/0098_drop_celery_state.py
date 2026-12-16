from django.db import migrations

# django_celery_beat's tables. The package is gone, so no model names them.
BEAT_TABLES = (
    "periodictask",
    "periodictasks",
    "crontabschedule",
    "intervalschedule",
    "solarschedule",
    "clockedschedule",
)


class Migration(migrations.Migration):
    """Drop what only Celery, its scheduler and Django's live scoring used."""

    dependencies = [("overbae", "0097_inferencecall_ttft")]

    operations = [
        migrations.DeleteModel(name="LiveScoringWork"),
        migrations.DeleteModel(name="LiveScoringProject"),
        migrations.DeleteModel(name="LiveScoringScheduler"),
        migrations.DeleteModel(name="ResearchWake"),
        migrations.RemoveField(model_name="evalrun", name="celery_task_id"),
        migrations.RemoveField(model_name="finetuningjob", name="celery_task_id"),
        migrations.RemoveField(model_name="operationalrun", name="next_collection_at"),
        migrations.RemoveField(model_name="datasetlandingwork", name="published_at"),
        migrations.RemoveIndex(model_name="datasetimport", name="dataset_import_publish"),
        migrations.RemoveField(model_name="datasetimport", name="published_at"),
        migrations.RemoveField(model_name="datasetimport", name="next_publish_at"),
        migrations.RemoveField(model_name="datasetimport", name="publish_attempts"),
        migrations.RemoveField(model_name="datasetimport", name="publish_owner"),
        migrations.RunSQL(
            [f"DROP TABLE IF EXISTS django_celery_beat_{name} CASCADE" for name in BEAT_TABLES],
            migrations.RunSQL.noop,
        ),
    ]
