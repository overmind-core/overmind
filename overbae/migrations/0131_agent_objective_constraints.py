import django.db.models.deletion
from django.db import migrations, models


def validate_bindings(apps, schema_editor):
    alias = schema_editor.connection.alias
    for task in (
        apps.get_model("overbae", "AgentTask")
        .objects.using(alias)
        .select_related("objective_record")
    ):
        if task.objective_record_id is None or task.objective_record.project_id != task.project_id:
            raise RuntimeError(f"Invalid task objective: {task.pk}")
    for event in (
        apps.get_model("overbae", "AgentTaskEvent").objects.using(alias).select_related("task")
    ):
        if (
            event.objective_record_id is None
            or event.objective_record_id != event.task.objective_record_id
        ):
            raise RuntimeError(f"Invalid event objective: {event.pk}")
    for occurrence in (
        apps.get_model("overbae", "AgentOccurrence")
        .objects.using(alias)
        .select_related("subscription", "objective_record", "input_event", "task")
    ):
        paired = (
            occurrence.objective_record_id is not None and occurrence.input_event_id is not None
        )
        if (
            bool(occurrence.objective_record_id) != bool(occurrence.input_event_id)
            or occurrence.state in {"admitted", "retained"}
            and not paired
            or paired
            and (
                occurrence.objective_record.project_id != occurrence.subscription.project_id
                or occurrence.input_event.objective_record_id != occurrence.objective_record_id
                or occurrence.task_id
                and occurrence.task.objective_record_id != occurrence.objective_record_id
            )
        ):
            raise RuntimeError(f"Invalid occurrence input: {occurrence.pk}")


class Migration(migrations.Migration):
    dependencies = [("overbae", "0130_agent_objective_backfill")]
    operations = [
        migrations.RunPython(validate_bindings, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="agenttask",
            name="objective_record",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="tasks",
                to="overbae.agentobjective",
            ),
        ),
        migrations.AlterField(
            model_name="agenttaskevent",
            name="objective_record",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="events",
                to="overbae.agentobjective",
            ),
        ),
        migrations.AddConstraint(
            model_name="agentoccurrence",
            constraint=models.CheckConstraint(
                condition=models.Q(objective_record__isnull=True, input_event__isnull=True)
                | models.Q(objective_record__isnull=False, input_event__isnull=False),
                name="agent_occurrence_input_pair",
            ),
        ),
        migrations.AddConstraint(
            model_name="agentoccurrence",
            constraint=models.CheckConstraint(
                condition=~models.Q(state__in=["admitted", "retained"])
                | models.Q(objective_record__isnull=False, input_event__isnull=False),
                name="agent_occurrence_admitted_input",
            ),
        ),
    ]
