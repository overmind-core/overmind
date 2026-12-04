from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0106_training_execution_monitoring")]

    operations = [
        migrations.AlterField(
            model_name="researchexperimenttrigger",
            name="kind",
            field=models.CharField(
                choices=[
                    ("schedule", "Schedule"),
                    ("failing_traces", "Failing Traces"),
                    ("dataset", "Dataset"),
                    ("api", "Api"),
                    ("integration", "Integration"),
                ],
                max_length=24,
            ),
        ),
    ]
