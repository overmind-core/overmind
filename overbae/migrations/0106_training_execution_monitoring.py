from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0105_experiment_node_report")]

    operations = [
        migrations.AddField(
            model_name="trainingexecution",
            name="monitoring",
            field=models.JSONField(default=dict),
        ),
    ]
