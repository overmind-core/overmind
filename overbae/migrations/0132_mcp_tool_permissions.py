from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0131_agent_objective_constraints")]

    operations = [
        migrations.AddField(
            model_name="mcpconnection",
            name="enabled",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="mcpconnection",
            name="disabled_tools",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
