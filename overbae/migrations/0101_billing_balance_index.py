from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("overbae", "0100_scoring_charges_name_openrouter")]

    operations = [
        # A concurrent build that fails leaves an invalid index with this name, and a
        # retry would then stop on it.
        migrations.RunSQL(
            "DROP INDEX CONCURRENTLY IF EXISTS billing_tel_balance_idx",
            migrations.RunSQL.noop,
        ),
        AddIndexConcurrently(
            model_name="billingtelemetry",
            index=models.Index(fields=["user"], include=["amount"], name="billing_tel_balance_idx"),
        ),
    ]
