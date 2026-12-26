from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("overbae", "0100_scoring_charges_name_openrouter")]

    operations = [
        AddIndexConcurrently(
            model_name="billingtelemetry",
            index=models.Index(fields=["user"], include=["amount"], name="billing_tel_balance_idx"),
        ),
    ]
