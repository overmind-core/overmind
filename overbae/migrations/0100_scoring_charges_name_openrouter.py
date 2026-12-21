from django.db import migrations
from django.db.models import F, Value
from django.db.models.functions import Concat


def name_the_provider(apps, schema_editor):
    """The collector named its charges by the model alone, so the provider check missed them."""
    apps.get_model("overbae", "BillingTelemetry").objects.filter(
        idempotency_key__startswith="scoring:"
    ).exclude(resource="").exclude(resource__startswith="openrouter ").update(
        resource=Concat(Value("openrouter "), F("resource"))
    )


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0099_traces_in_the_collector"),
    ]

    operations = [
        migrations.RunPython(name_the_provider, migrations.RunPython.noop),
    ]
