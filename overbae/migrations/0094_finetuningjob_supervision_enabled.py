from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0093_project_integrations")]

    operations = [
        migrations.AddField(
            model_name="finetuningjob",
            name="supervision_enabled",
            field=models.BooleanField(default=True),
        ),
    ]
