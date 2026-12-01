from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0101_research_sdk_session"),
    ]

    operations = [
        migrations.AlterField(
            model_name="billingtelemetry",
            name="service",
            field=models.CharField(
                choices=[
                    ("grant", "Grant"),
                    ("purchase", "Purchase"),
                    ("finetuning-job", "Finetuning job"),
                    ("inference", "Inference"),
                    ("inference-ft-model", "Fine-tuned inference"),
                    ("dedicated-inference", "Dedicated inference"),
                    ("data-workshop", "Data workshop"),
                    ("research", "Research"),
                    ("evaluation", "Evaluation"),
                    ("assistant", "Assistant"),
                    ("workspace", "Assistant workspace"),
                ],
                max_length=32,
            ),
        ),
        migrations.AlterField(
            model_name="evalrun",
            name="mode",
            field=models.CharField(
                choices=[
                    ("recorded", "Recorded"),
                    ("generate", "Generate"),
                    ("provided", "Provided"),
                ],
                default="recorded",
                max_length=16,
            ),
        ),
    ]
