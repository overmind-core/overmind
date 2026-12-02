from django.db import migrations, models
from django.db.models import F


def to_credits(apps, schema_editor):
    trigger = apps.get_model("overbae", "ExperimentTrigger")
    trigger.objects.exclude(max_spend_credits=None).update(
        max_spend_credits=F("max_spend_credits") * 100
    )


def to_usd(apps, schema_editor):
    trigger = apps.get_model("overbae", "ExperimentTrigger")
    trigger.objects.exclude(max_spend_credits=None).update(
        max_spend_credits=F("max_spend_credits") / 100
    )


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0079_metered_container"),
    ]

    operations = [
        migrations.RenameField(
            model_name="experimenttrigger",
            old_name="max_spend_usd",
            new_name="max_spend_credits",
        ),
        migrations.AlterField(
            model_name="experimenttrigger",
            name="max_spend_credits",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True),
        ),
        migrations.RunPython(to_credits, to_usd),
    ]
