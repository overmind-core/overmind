from django.db import migrations
from django.db.models import F, Q
from django.utils import timezone


def close_directed_tasks(apps, schema_editor):
    alias = schema_editor.connection.alias
    tasks = apps.get_model("overbae", "AgentTask").objects.using(alias)
    decisions = apps.get_model("overbae", "AgentDecisionRequest").objects.using(alias)
    terminal = ("cancelled", "succeeded", "failed")
    affected = (
        tasks.exclude(state__in=terminal)
        .filter(
            (
                Q(grant__has_key="requested_automation")
                & ~Q(grant__requested_automation=None)
                & ~Q(grant__requested_automation="")
            )
            | Q(result__waiting="authoring")
            | Q(invocations__state__in=("proposed", "approved", "running"))
        )
        .distinct()
    )
    # A parent must not reinterpret an explicitly directed child as permission to
    # improvise a different operation after upgrade.
    roots = {root or pk for pk, root in affected.values_list("pk", "root_id")}
    now = timezone.now()
    for root in roots:
        open_tree = tasks.filter(Q(pk=root) | Q(root_id=root)).exclude(state__in=terminal)
        decisions.filter(task_id__in=open_tree.values("pk"), state="pending").update(
            state="cancelled"
        )
        for task in open_tree.iterator():
            task.result = {
                **task.result,
                "reason": "automation_retired",
                "summary": "The saved automation was retired. Submit a new task to the agent.",
            }
            tasks.filter(pk=task.pk).update(
                state="cancelled",
                version=F("version") + 1,
                completed_at=now,
                trace_export_due_at=now,
                result=task.result,
            )


class Migration(migrations.Migration):
    dependencies = [("overbae", "0111_retire_experiment_admission")]
    operations = [migrations.RunPython(close_directed_tasks, migrations.RunPython.noop)]
