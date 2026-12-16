from django.db import migrations
from django.db.models import F, Q
from django.utils import timezone


def close_interactive_waits(apps, schema_editor):
    alias = schema_editor.connection.alias
    decisions = apps.get_model("overbae", "AgentDecisionRequest").objects.using(alias)
    tasks = apps.get_model("overbae", "AgentTask").objects.using(alias)
    pending = decisions.filter(state="pending")
    now = timezone.now()
    for decision in pending.order_by("pk").iterator():
        # Previously pending plans were never authorized for unattended dispatch.
        tasks.filter(
            Q(result__decision=str(decision.pk)) | Q(result__waiting="input"),
            pk=decision.task_id,
            state="waiting",
        ).update(
            state="failed",
            completed_at=now,
            trace_export_due_at=now,
            version=F("version") + 1,
            result={
                "reason": "unmet_prerequisite",
                "summary": "The task ended with an unresolved interactive request.",
                "decision": str(decision.pk),
                **(
                    {
                        "missing_inputs": [
                            q["question"] for q in decision.questions if q.get("question")
                        ]
                    }
                    if decision.kind == "question"
                    else {}
                ),
            },
        )
    pending.update(state="cancelled")


class Migration(migrations.Migration):
    dependencies = [("overbae", "0112_retire_workflow_task_grants")]
    operations = [migrations.RunPython(close_interactive_waits, migrations.RunPython.noop)]
