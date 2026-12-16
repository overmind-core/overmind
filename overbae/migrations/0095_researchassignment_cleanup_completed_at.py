from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0094_finetuningjob_supervision_enabled")]

    operations = [
        migrations.AddField(
            model_name="researchassignment",
            name="cleanup_completed_at",
            field=models.DateTimeField(null=True, db_index=True),
        ),
    ]
