from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0096_billing_budget"),
    ]

    operations = [
        migrations.AddField(
            model_name="inferencecall",
            name="ttft_ms",
            field=models.FloatField(blank=True, null=True),
        ),
    ]
