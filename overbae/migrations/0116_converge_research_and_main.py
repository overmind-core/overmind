import django.db.models.deletion
from django.db import migrations, models

from overbae.migration_operations import RetainField


def allow_either_subject(apps, schema_editor):
    thread = apps.get_model("overbae", "AssistantThread")
    table = schema_editor.quote_name(thread._meta.db_table)
    # An already-applied main0075 has NOT NULL despite the replacement's nullable state.
    for name in ("dataset", "experiment"):
        column = schema_editor.quote_name(thread._meta.get_field(name).column)
        schema_editor.execute(f"ALTER TABLE {table} ALTER COLUMN {column} DROP NOT NULL")


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0080_trigger_cap_credits"),
        ("overbae", "0108_slack_run_subscription"),
    ]
    operations = [
        RetainField(
            model_name="assistantthread",
            name="dataset",
            field=models.OneToOneField(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="assistant_thread",
                to="overbae.dataset",
            ),
        ),
        migrations.RunPython(allow_either_subject, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="assistantthread",
            name="experiment",
            field=models.OneToOneField(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="assistant_thread",
                to="overbae.experiment",
            ),
        ),
    ]
