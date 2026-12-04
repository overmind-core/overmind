from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0071_experiments"),
    ]

    operations = [
        migrations.AddField(
            model_name="experiment",
            name="request_fingerprint",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
    ]
