from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0116_research_request_schema_idx")]
    operations = [
        migrations.AddField(
            model_name="managedagent",
            name="specialty",
            field=models.CharField(editable=False, max_length=24, null=True),
        ),
        migrations.AddConstraint(
            model_name="managedagent",
            constraint=models.UniqueConstraint(
                fields=("project", "specialty"), name="project_agent_specialty"
            ),
        ),
    ]
