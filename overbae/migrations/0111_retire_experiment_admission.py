from django.db import migrations
from django.utils import timezone


def retire_admission(apps, schema_editor):
    alias = schema_editor.connection.alias
    apps.get_model("django_celery_beat", "PeriodicTask").objects.using(alias).filter(
        task="overbae.tasks.research.fire_triggers"
    ).update(enabled=False)
    apps.get_model("overbae", "ResearchExperimentTrigger").objects.using(alias).filter(
        enabled=True
    ).update(enabled=False, disabled_at=timezone.now())
    apps.get_model("overbae", "AgentSubscription").objects.using(alias).filter(
        source="workflow_completion"
    ).update(enabled=False)
    apps.get_model("overbae", "AgentWorkflowBinding").objects.using(alias).filter(
        enabled=True
    ).update(enabled=False)


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0110_agent_execution_tracing"),
        ("django_celery_beat", "0001_initial"),
    ]
    operations = [migrations.RunPython(retire_admission, migrations.RunPython.noop)]
