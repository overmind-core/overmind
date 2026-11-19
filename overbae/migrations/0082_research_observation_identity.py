from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0081_connector_import_receipts")]

    operations = [
        migrations.AddField(
            model_name="researchaction",
            name="trace_context",
            field=models.JSONField(default=dict),
        ),
        migrations.AddField(
            model_name="researchassignment",
            name="trace_context",
            field=models.JSONField(default=dict),
        ),
        migrations.AddField(
            model_name="researchagent",
            name="observed_generation",
            field=models.PositiveBigIntegerField(default=0),
        ),
    ]
