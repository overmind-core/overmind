import json
from copy import deepcopy
from uuid import uuid4

from django.db import migrations
from django.utils import timezone

NATIVE_RECORDS = {
    "partition_dataset": ("DataPartitionPlan", "partition", "agent-partition:"),
    "assemble_dataset": ("WorkshopTask", "workshop", "agent-workshop:"),
    "prepare_dataset": ("DatasetPipelineRun", "run", "agent-preparation:"),
    "train_model": ("FinetuningJob", "job", "agent-training:"),
    "benchmark_checkpoint": ("NativeEvaluationPlan", "evaluation", "agent-checkpoint:"),
    "evaluate": ("EvalRun", "runs", "agent-evaluation:"),
    "repair_evaluation_cells": ("EvalRun", "runs", "agent-evaluation:"),
    "capture_selection": ("DatasetImport", "import", None),
    "capture_signal_traces": ("DatasetImport", "import", None),
}


def admitted_effect(action, apps, alias):
    if not action:
        return False
    if action.state != "prepared" or action.native_state is not None:
        return True
    if action.native_owner_id or any(
        name in action.retained for name in ("native_permit", "native_migration")
    ):
        return True
    family = NATIVE_RECORDS.get(action.operation)
    if family is None:
        return False
    model, field, prefix = family
    if action.result.get(field):
        return True
    query = apps.get_model("overbae", model).objects.using(alias)
    query = (
        query.filter(request_key=prefix + str(action.pk))
        if prefix
        else query.filter(inputs__agent_action=str(action.pk))
    )
    return query.exists()


def migrate(apps, schema_editor):
    alias = schema_editor.connection.alias
    runs = apps.get_model("overbae", "AgentRun")
    actions = apps.get_model("overbae", "AgentAction")
    events = apps.get_model("overbae", "AgentTaskEvent")
    wakes = apps.get_model("overbae", "AgentWake")
    task_model = apps.get_model("overbae", "AgentTask")
    now = timezone.now()
    for run in runs.objects.using(alias).select_related("task__objective_record").iterator():
        key = "decision-contract:" + str(run.pk)
        if (
            run.packet.get("decision_contract")
            or events.objects.using(alias).filter(task_id=run.task_id, key=key).exists()
        ):
            continue
        task = run.task
        action = actions.objects.using(alias).filter(run_id=run.pk).first()
        before = {
            "packet": deepcopy(run.packet),
            "response": deepcopy(run.response),
            "call_metrics": deepcopy(run.call_metrics),
            "state": run.state,
            "epoch": str(run.epoch),
            "lease_until": run.lease_until.isoformat(),
            "recovery_after": run.recovery_after.isoformat() if run.recovery_after else None,
            "recovery_token": str(run.recovery_token) if run.recovery_token else None,
            "recovery_lease_until": run.recovery_lease_until.isoformat()
            if run.recovery_lease_until
            else None,
            "arguments": deepcopy(action.arguments) if action else None,
        }
        conversion = "no_action"
        if action:
            arguments = deepcopy(action.arguments)
            if isinstance(arguments.get("parameters"), dict):
                conversion = "object_retained"
            else:
                raw = arguments.get("parameters_json")
                try:
                    parameters = json.loads(raw) if isinstance(raw, str) else raw
                except (ValueError, TypeError):
                    parameters = None
                if isinstance(parameters, dict):
                    conversion = "json_object"
                    arguments["parameters"] = parameters
                elif isinstance(arguments.get("validated_parameters"), dict):
                    conversion = "validated_object"
                    arguments["parameters"] = deepcopy(arguments["validated_parameters"])
                else:
                    conversion = "unavailable" if raw is not None else "no_native_parameters"
            arguments.pop("parameters_json", None)
            actions.objects.using(alias).filter(pk=action.pk).update(arguments=arguments)
        active = task.state not in {
            "succeeded",
            "failed",
            "cancelled",
        } and task.objective_record.state in {"active", "waiting"}
        disposition = "history"
        if admitted_effect(action, apps, alias):
            if active and action.state == "prepared" and action.native_state is None:
                raise RuntimeError(
                    f"Native action {action.pk} needs effect recovery before decision contract cutover"
                )
            disposition = "effect_retained"
        elif active and run.state in {"prepared", "calling", "answered"}:
            if run.state == "calling" and not run.response:
                disposition = "reconcile_unknown"
                run.recovery_after = now
            else:
                disposition = "fenced_unapplied"
                run.state = "superseded"
                run.recovery_after = None
                if task.state == "blocked" and task.result.get("reason") == "model_outcome_unknown":
                    task_model.objects.using(alias).filter(pk=task.pk).update(state="queued")
            run.epoch = uuid4()
            run.lease_until = now
            run.recovery_token = run.recovery_lease_until = None
            run.save(
                using=alias,
                update_fields=[
                    "state",
                    "epoch",
                    "lease_until",
                    "recovery_after",
                    "recovery_token",
                    "recovery_lease_until",
                ],
            )
            wakes.objects.using(alias).get_or_create(task_id=task.pk, request_key=key)
        events.objects.using(alias).create(
            task_id=task.pk,
            objective_record_id=task.objective_record_id,
            key=key,
            objective_key=key,
            kind="decision_contract_migrated",
            payload={
                "run": str(run.pk),
                "action": str(action.pk) if action else None,
                "before": before,
                "arguments": conversion,
                "disposition": disposition,
            },
        )


class Migration(migrations.Migration):
    dependencies = [("overbae", "0133_merge_mcp_tool_permissions")]
    operations = [migrations.RunPython(migrate, migrations.RunPython.noop)]
