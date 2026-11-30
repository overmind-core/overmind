from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0099_slack_notifications"),
    ]

    operations = [
        migrations.AddField(
            model_name="datasetpipelinepackage",
            name="authorship",
            field=models.JSONField(default=dict),
        ),
    ]
