from django.db import migrations, models


def mark_leads(apps, schema_editor):
    apps.get_model("overbae", "ResearchAgent").objects.filter(parent__isnull=True).update(
        role="lead"
    )


class Migration(migrations.Migration):
    dependencies = [("overbae", "0071_research_billing")]

    operations = [
        migrations.AddField(
            model_name="researchagent",
            name="role",
            field=models.CharField(default="research", max_length=24),
        ),
        migrations.AddField(
            model_name="researchagent", name="work_order", field=models.JSONField(default=dict)
        ),
        migrations.AddField(
            model_name="researchagent",
            name="inbox_after",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.RunPython(mark_leads, migrations.RunPython.noop),
    ]
