from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0108_agentaction_retained")]
    operations = [
        migrations.AlterField(
            model_name="agentaction",
            name="retained",
            field=models.JSONField(default=dict, db_default={}),
        ),
    ]
