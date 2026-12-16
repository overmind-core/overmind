import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def set_project_ownership(apps, schema_editor):
    agents = apps.get_model("overbae", "ManagedAgent").objects.using(schema_editor.connection.alias)
    agents.filter(specialty__isnull=False).update(created_by=None)


class Migration(migrations.Migration):
    dependencies = [("overbae", "0117_managed_agent_specialty")]
    operations = [
        migrations.AlterField(
            model_name="managedagent",
            name="created_by",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.RunPython(set_project_ownership),
        migrations.AddConstraint(
            model_name="managedagent",
            constraint=models.CheckConstraint(
                condition=models.Q(specialty__isnull=True, created_by__isnull=False)
                | models.Q(specialty__isnull=False, created_by__isnull=True),
                name="managed_agent_role_ownership",
            ),
        ),
    ]
