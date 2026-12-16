from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0097_researchexperiment_icon")]

    operations = [
        migrations.AlterField(
            model_name="researchexperiment",
            name="icon",
            field=models.TextField(default="agent"),
        ),
    ]
