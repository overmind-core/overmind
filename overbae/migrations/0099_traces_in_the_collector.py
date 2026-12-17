import django.db.models.deletion
from django.db import migrations, models

TRACE_TABLES = (
    "overbae_signalevent",
    "overbae_signalsubscription",
    "overbae_span",
    "overbae_conversation",
)
MEASURED_COLUMNS = ("cli_version", "usage_stats", "last_activity_at")


def retire(apps, schema_editor):
    """Detach the old trace tables. A database that holds traces keeps them: the collector still
    copies from them, and ``manage.py drop_postgres_traces`` drops them once it has every one."""
    with schema_editor.connection.cursor() as cursor:
        # A project or capability can be deleted while its old rows are still here.
        cursor.execute(
            "SELECT conrelid::regclass::text, conname FROM pg_constraint "
            "WHERE contype = 'f' AND conrelid = ANY(%s::regclass[])",
            [list(TRACE_TABLES)],
        )
        for table, constraint in cursor.fetchall():
            cursor.execute(f'ALTER TABLE {table} DROP CONSTRAINT "{constraint}"')
        held = " OR ".join(f"EXISTS (SELECT 1 FROM {table})" for table in TRACE_TABLES)
        cursor.execute(f"SELECT {held}")
        if cursor.fetchone()[0]:
            # The release before this one still reads these columns while it is replaced.
            cursor.execute(
                "ALTER TABLE overbae_capability ALTER COLUMN cli_version SET DEFAULT 'unknown', "
                "ALTER COLUMN usage_stats SET DEFAULT '{}'::jsonb"
            )
            return
        cursor.execute(f"DROP TABLE {', '.join(TRACE_TABLES)}")
        for column in MEASURED_COLUMNS:
            cursor.execute(f"ALTER TABLE overbae_capability DROP COLUMN {column}")


def forget_trace_nodes(apps, schema_editor):
    """The context graph indexes Postgres records, and these kinds have none any more."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            "CREATE TEMPORARY TABLE forgotten ON COMMIT DROP AS "
            "SELECT id FROM overbae_contextnode WHERE kind IN ('span', 'conversation', 'signal')"
        )
        for end in ("source_id", "target_id"):
            cursor.execute(
                f"DELETE FROM overbae_contextedge WHERE {end} IN (SELECT id FROM forgotten)"
            )
        cursor.execute("DELETE FROM overbae_contextnode WHERE id IN (SELECT id FROM forgotten)")
        cursor.execute(
            "UPDATE overbae_contextgraph SET coverage = coverage - 'span' - 'conversation' - 'signal'"
        )


class Migration(migrations.Migration):
    """Traces, their scores, signals and sessions live only in the collector."""

    dependencies = [("overbae", "0098_drop_celery_state")]

    operations = [
        migrations.RunPython(forget_trace_nodes, migrations.RunPython.noop),
        migrations.CreateModel(
            name="TraceDay",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("day", models.DateField()),
                ("spans", models.BigIntegerField()),
                ("traces", models.BigIntegerField()),
                ("first_received_at", models.DateTimeField()),
                ("last_received_at", models.DateTimeField()),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="trace_days",
                        to="overbae.project",
                    ),
                ),
            ],
            options={
                "indexes": [models.Index(fields=["day"], name="trace_day_day")],
                "constraints": [
                    models.UniqueConstraint(fields=("project", "day"), name="uniq_trace_day")
                ],
            },
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunPython(retire, migrations.RunPython.noop)],
            state_operations=[
                migrations.DeleteModel(name="SignalEvent"),
                migrations.DeleteModel(name="SignalSubscription"),
                migrations.DeleteModel(name="Span"),
                migrations.DeleteModel(name="Conversation"),
                *(
                    migrations.RemoveField(model_name="capability", name=column)
                    for column in MEASURED_COLUMNS
                ),
            ],
        ),
    ]
