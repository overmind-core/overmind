from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0107_agent_trigger_owner_membership")]
    operations = [
        migrations.AddField(
            model_name="agentaction", name="retained", field=models.JSONField(default=dict)
        ),
    ]
