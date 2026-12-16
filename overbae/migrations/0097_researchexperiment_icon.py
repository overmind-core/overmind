from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0096_billing_budget")]

    operations = [
        migrations.AddField(
            model_name="researchexperiment",
            name="icon",
            field=models.CharField(default="agent", max_length=32),
        ),
    ]
