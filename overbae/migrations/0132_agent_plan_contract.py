import hashlib
import json
import re
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from django.db import migrations
from jsonschema import Draft202012Validator, FormatChecker


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def operation_contracts():
    raw = Path(__file__).with_name("agent_plan_contract_0132.json").read_bytes()
    if (
        hashlib.sha256(raw).hexdigest()
        != "c03b185e478f465a66765aca0d4ed8b60e92819586c419417c5b5b6f87039049"
    ):
        raise RuntimeError("The frozen agent plan operation contracts changed")
    return json.loads(raw)


VALIDATORS = {
    "read": ("receipt.read.v1", {}),
    "artifact": ("artifact.retained.v1", {"artifact_kind": None}),
    "execution": ("execution.completed.v1", {"disposition": "succeeded"}),
    "review": ("review.coverage.v1", {"targets": []}),
}
LIMITS = {
    "max_steps": (30, 1, 100),
    "max_concurrent": (6, 1, 6),
    "operation_timeout_seconds": (7200, 60, 604800),
}
STATES = {
    "queued": "ready",
    "running": "running",
    "waiting": "waiting",
    "blocked": "waiting",
    "succeeded": "delivered",
    "failed": "unmet",
    "cancelled": "cancelled",
}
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


def key(value):
    if not isinstance(value, str) or re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value) is None:
        raise RuntimeError("Invalid retained plan key")
    return value


def positive(value):
    if type(value) is not int or value < 1:
        raise RuntimeError("Invalid retained plan revision")
    return value


def reference(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 512:
        raise RuntimeError("Invalid retained output reference")
    return value


def task_chain(task, tasks):
    result, seen = [], set()
    while task is not None:
        if task.pk in seen:
            raise RuntimeError("Cyclic retained task ancestry")
        seen.add(task.pk)
        result.append(task)
        if task.parent_id is None:
            break
        task = tasks.get(str(task.parent_id))
        if task is None:
            raise RuntimeError("Retained parent is outside the objective")
    return result


def scope_from_task(task, objective, tasks, contracts):
    grants = [task.grant, objective.grant, *(row.grant for row in task_chain(task, tasks)[1:])]
    names = {name for name, contract in contracts.items() if contract["audience"] != "operator"}
    for grant in grants:
        allowed = grant.get("operations")
        if allowed is not None:
            if not isinstance(allowed, list) or set(allowed) - contracts.keys():
                raise RuntimeError("Retained scope names an unavailable operation")
            names.intersection_update(allowed)
        if "read" not in grant.get("families", []):
            names = {
                name
                for name in names
                if contracts[name]["effect"] != "read" or contracts[name]["audience"] == "catalogue"
            }
    names = {name for name in names if set(contracts[name]["requires"]).issubset(names)}
    limits = {}
    for name, (default, lower, upper) in LIMITS.items():
        values = [grant.get(name, default) for grant in grants]
        if any(type(value) is not int or not lower <= value <= upper for value in values):
            raise RuntimeError("Invalid retained task limits")
        limits[name] = min(values)
    for name in ("max_spend_usd", "max_decision_spend_usd"):
        values = [Decimal(str(grant[name])) for grant in grants if grant.get(name) is not None]
        if any(not value.is_finite() or value < 0 for value in values):
            raise RuntimeError("Invalid retained financial limit")
        limits[name] = str(min(values)) if values else None
    allowance = min(grant.get("decision_allowance", grant.get("max_steps", 30)) for grant in grants)
    if type(allowance) is not int or not 0 <= allowance <= 100:
        raise RuntimeError("Invalid retained decision allowance")
    children = min(
        grant.get("max_children", 0) if "delegate" in grant.get("families", []) else 0
        for grant in grants
    )
    if type(children) is not int or not 0 <= children <= 12:
        raise RuntimeError("Invalid retained delegation allowance")
    bindings = list(
        dict.fromkeys(str(UUID(str(value))) for value in task.grant.get("shared_reads", []))
    )
    if len(bindings) > 100:
        raise RuntimeError("Retained receipt bindings exceed the plan contract")
    sources = list(dict.fromkeys(objective.source_bindings.get("references", [])))
    if len(sources) > 100:
        raise RuntimeError("Retained source bindings exceed the assignment contract")
    return {
        "operations": sorted(names),
        "sources": [reference(value) for value in sources],
        "receipt_bindings": bindings,
        "limits": limits,
        "decision_allowance": allowance,
        "max_children": children,
    }


def read_steps(payload, objective, tasks, contracts):
    positive(payload.get("revision"))
    rows = payload.get("steps")
    if not isinstance(rows, list) or len(rows) > 12:
        raise RuntimeError("Invalid retained milestone collection")
    result = {}
    for step in rows:
        name = key(step.get("key"))
        if name in result:
            raise RuntimeError("Duplicate retained milestone")
        owner = tasks.get(str(step.get("owner")))
        if owner is None or owner.project_id != objective.project_id:
            raise RuntimeError("Retained milestone owner is outside its objective")
        operation = step.get("operation")
        kind = step.get("evidence")
        description = step.get("goal")
        if (
            operation not in contracts
            or kind not in VALIDATORS
            or step.get("state") not in {"open", "verified", "retired"}
        ):
            raise RuntimeError("Invalid retained milestone contract")
        if not isinstance(description, str) or not 1 <= len(description.strip()) <= 512:
            raise RuntimeError("Retained milestone has no bounded description")
        constraints = json.loads(step.get("match_json", "{}"))
        schema = {**contracts[operation]["arguments"], "required": []}
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(constraints)
        if not isinstance(constraints, dict):
            raise RuntimeError("Retained argument constraints must be an object")
        references = step.get("references", [])
        if not isinstance(references, list) or len(references) > 100:
            raise RuntimeError("Invalid retained milestone references")
        validator, parameters = VALIDATORS[kind]
        result[name] = {
            "definition": {
                "key": name,
                "description": description,
                "required": step["state"] != "retired",
                "output_kind": kind,
                "operation": operation,
                "argument_constraints": constraints,
                "references": list(dict.fromkeys(reference(value) for value in references)),
                "validator": validator,
                "validator_parameters": deepcopy(parameters),
                "validity": "pinned_snapshot" if kind == "artifact" else "revalidate",
                "required_review": None,
            },
            "owner": owner,
            "original": step,
        }
    return result


def assignment_definition(task, scope, obligations, tasks):
    if task.agent_id is None or task.agent.project_id != task.project_id:
        raise RuntimeError("A retained specialist needs a project role")
    name = key(task.assignment_key)
    positive(task.assignment_revision)
    parent = next((row for row in task_chain(task, tasks)[1:] if row.assignment_key), None)
    if not isinstance(task.objective, str) or not 1 <= len(task.objective) <= 15000:
        raise RuntimeError("Retained assignment brief is unavailable")
    return {
        "key": name,
        "agent_id": str(task.agent_id),
        "brief": task.objective,
        "scope": scope,
        "parent_assignment": {"key": parent.assignment_key, "revision": parent.assignment_revision}
        if parent
        else None,
        "obligation_ids": obligations,
        "prerequisites": [],
        "input_bindings": [],
    }


def convert_snapshot(
    payload, *, objective, tasks, scopes, contracts, previous, observed_at, final=False
):
    rows = read_steps(payload, objective, tasks, contracts)
    previous_obligations = {item["key"]: item for item in previous["obligations"]}
    if previous_obligations.keys() - rows.keys():
        raise RuntimeError("Retained plan lost milestones without retirement")
    previous_assignments = {item["key"]: item for item in previous["assignments"]}
    included = {str(item["owner"].pk) for item in rows.values() if item["owner"].assignment_key}
    included.update(
        str(task.pk) for task in tasks.values() if task.assignment_key in previous_assignments
    )
    if final:
        included.update(str(task.pk) for task in tasks.values() if task.assignment_key)
    for identifier in list(included):
        included.update(
            str(row.pk) for row in task_chain(tasks[identifier], tasks)[1:] if row.assignment_key
        )
    for identifier in included:
        if not final and tasks[identifier].created_at > observed_at:
            raise RuntimeError("A retained plan refers to a task not yet admitted")
    for row in rows.values():
        if row["definition"]["output_kind"] == "review":
            subjects = row["original"].get("review_subjects", [])
            if not isinstance(subjects, list) or any(
                str(subject) not in tasks for subject in subjects
            ):
                raise RuntimeError("Retained review subject is outside its objective")
    obligations = {
        name: {**deepcopy(item["definition"]), "revision": 1} for name, item in rows.items()
    }
    assignments = []
    # Review targets and their owners both carry revisions; settle those pins together.
    for _ in range(2 * len(rows) + 2 * len(included) + 2):
        before = digest([assignments, obligations])
        for name, obligation in obligations.items():
            prior = previous_obligations.get(name)
            definition = {k: v for k, v in obligation.items() if k != "revision"}
            changed = prior and definition != {k: v for k, v in prior.items() if k != "revision"}
            obligation["revision"] = prior["revision"] + bool(changed) if prior else 1
        by_task = {}
        for name, item in sorted(rows.items()):
            if item["owner"].assignment_key:
                by_task.setdefault(str(item["owner"].pk), []).append(
                    {"key": name, "revision": obligations[name]["revision"]}
                )
        assignments = []
        for identifier in sorted(included):
            task = tasks[identifier]
            definition = assignment_definition(
                task, scopes[identifier], by_task.get(identifier, []), tasks
            )
            prior = previous_assignments.get(definition["key"])
            changed = prior and definition != {
                k: v for k, v in prior.items() if k not in {"revision", "task_id", "state"}
            }
            revision = prior["revision"] + bool(changed) if prior else task.assignment_revision
            bound = revision == task.assignment_revision
            state = (
                STATES[task.state]
                if final or task.completed_at and task.completed_at <= observed_at
                else "ready"
            )
            assignments.append(
                {
                    **definition,
                    "revision": revision,
                    "task_id": identifier if bound else None,
                    "state": state if bound else "superseded",
                }
            )
        owners = {item["key"]: item for item in assignments}
        for name, row in rows.items():
            if row["definition"]["output_kind"] != "review":
                continue
            subjects = row["original"].get("review_subjects", [])
            obligations[name]["validator_parameters"]["targets"] = [
                {
                    "assignment_key": target["owner"].assignment_key,
                    "assignment_revision": owners[target["owner"].assignment_key]["revision"]
                    if target["owner"].assignment_key
                    else None,
                    "obligation_key": target_name,
                    "obligation_revision": obligations[target_name]["revision"],
                }
                for target_name, target in sorted(rows.items())
                if str(target["owner"].pk) in subjects
                and target["definition"]["output_kind"] != "review"
            ]
        if digest([assignments, obligations]) == before:
            break
    else:
        raise RuntimeError("Retained review revisions did not converge")
    if len(assignments) > 12:
        raise RuntimeError("Retained assignments exceed the plan contract")
    return {
        "revision": payload["revision"],
        "assignments": assignments,
        "obligations": list(obligations.values()),
        "actor": payload.get("actor"),
        "action": payload.get("action"),
        "reason": str(payload.get("reason", ""))[:512],
    }


def retain_nominations(event, converted, objective, tasks, apps, alias):
    obligations = {item["key"]: item for item in converted["obligations"]}
    assignments = {item["key"]: item for item in converted["assignments"]}
    for step in event.payload["steps"]:
        if step["state"] != "verified" or step["evidence"] == "review" or not step.get("source"):
            continue
        try:
            source = str(UUID(step["source"]))
        except (ValueError, TypeError):
            continue
        if (
            not apps.get_model("overbae", "AgentAction")
            .objects.using(alias)
            .filter(pk=source, run__task__objective_record=objective)
            .exists()
        ):
            continue
        obligation = obligations[step["key"]]
        owner = tasks[str(step["owner"])]
        request = {
            "objective": str(objective.pk),
            "assignment_key": owner.assignment_key,
            "assignment_revision": assignments[owner.assignment_key]["revision"]
            if owner.assignment_key
            else None,
            "obligation_key": obligation["key"],
            "obligation_revision": obligation["revision"],
            "validator": obligation["validator"],
            "validator_parameters": obligation["validator_parameters"],
            "actions": [source],
            "references": obligation["references"],
            "review": None,
            "validity": obligation["validity"],
            "cause": f"plan-contract:{event.pk}:{obligation['key']}",
        }
        evidence = {
            "status": "unavailable",
            "source_stamps": [],
            "outputs": [],
            "measurements": {},
            "reasons": [
                {
                    "code": "historical_proof_unvalidated",
                    "reference": f"action:{source}",
                    "detail": "Retained proof requires current authority and domain validation.",
                }
            ],
        }
        identity = {
            name: request[name]
            for name in (
                "objective",
                "assignment_key",
                "assignment_revision",
                "obligation_key",
                "obligation_revision",
                "validator",
                "cause",
            )
        }
        event_key = f"acceptance:{digest(identity)}"
        apps.get_model("overbae", "AgentTaskEvent").objects.using(alias).create(
            objective_record=objective,
            task_id=event.task_id,
            objective_key=event_key,
            key=event_key,
            recipient_key=owner.assignment_key,
            kind="acceptance_recorded",
            payload={
                "request": request,
                "request_fingerprint": digest(request),
                "result": {
                    **evidence,
                    "fingerprint": digest({"request": request, "evidence": evidence}),
                    "observed_at": event.created_at.isoformat(),
                },
            },
        )


def migrate(apps, schema_editor):
    alias = schema_editor.connection.alias
    contracts = operation_contracts()
    objective_model = apps.get_model("overbae", "AgentObjective")
    task_model = apps.get_model("overbae", "AgentTask")
    event_model = apps.get_model("overbae", "AgentTaskEvent")
    run_model = apps.get_model("overbae", "AgentRun")
    action_model = apps.get_model("overbae", "AgentAction")
    for objective in objective_model.objects.using(alias).order_by("pk").iterator():
        marker = f"plan-contract:objective:{objective.pk}"
        if (
            event_model.objects.using(alias)
            .filter(objective_record=objective, objective_key=marker)
            .exists()
        ):
            continue
        tasks = {
            str(row.pk): row
            for row in task_model.objects.using(alias)
            .filter(objective_record=objective)
            .select_related("agent")
        }
        if str(objective.origin_task_id) not in tasks:
            raise RuntimeError("The retained objective has no origin task")
        if any(row.project_id != objective.project_id for row in tasks.values()):
            raise RuntimeError("Retained task crosses project authority")
        events = list(
            event_model.objects.using(alias)
            .filter(objective_record=objective, kind="plan_updated")
            .order_by("id")
        )
        if events and all(
            "assignments" in event.payload and "steps" not in event.payload for event in events
        ):
            continue
        if objective.plan_revision != (events[-1].payload.get("revision") if events else 0):
            raise RuntimeError("Objective revision disagrees with its retained plan")
        assigned = [row.assignment_key for row in tasks.values() if row.assignment_key]
        if len(set(assigned)) != len(assigned):
            raise RuntimeError("Old task identities ambiguously reuse a logical assignment")
        scopes = {
            identifier: scope_from_task(task, objective, tasks, contracts)
            for identifier, task in tasks.items()
            if task.assignment_key
        }
        for scope in scopes.values():
            if action_model.objects.using(alias).filter(
                pk__in=scope["receipt_bindings"], run__task__project_id=objective.project_id
            ).count() != len(scope["receipt_bindings"]):
                raise RuntimeError("Retained receipt binding is missing or outside the project")
        previous = {
            "revision": 0,
            "assignments": [],
            "obligations": [],
            "actor": None,
            "action": None,
            "reason": "",
        }
        original = {"revision": 1, "steps": []}
        for event in events:
            original = deepcopy(event.payload)
            if original.get("revision", 0) <= previous["revision"]:
                raise RuntimeError("Retained plan revisions are not increasing")
            if (
                str(event.task_id) not in tasks
                or original.get("actor")
                and str(original["actor"]) not in tasks
            ):
                raise RuntimeError("Retained plan actor is outside the objective")
            if (
                original.get("action")
                and not action_model.objects.using(alias)
                .filter(pk=original["action"], run__task__objective_record=objective)
                .exists()
            ):
                raise RuntimeError("Retained plan action is outside the objective")
            converted = convert_snapshot(
                original,
                objective=objective,
                tasks=tasks,
                scopes=scopes,
                contracts=contracts,
                previous=previous,
                observed_at=event.created_at,
            )
            audit_key = f"plan-contract:event:{event.pk}"
            event_model.objects.using(alias).create(
                objective_record=objective,
                task_id=event.task_id,
                objective_key=audit_key,
                key=audit_key,
                kind="plan_contract_migrated",
                payload={
                    "event": event.pk,
                    "original": original,
                    "original_fingerprint": digest(original),
                    "converted_fingerprint": digest(converted),
                },
            )
            event_model.objects.using(alias).filter(pk=event.pk).update(payload=converted)
            retain_nominations(event, converted, objective, tasks, apps, alias)
            previous = converted
        final_payload = {
            **original,
            "revision": previous["revision"] + 1,
            "reason": "Retained assignment bindings",
            "actor": str(objective.origin_task_id),
            "action": None,
        }
        final = convert_snapshot(
            final_payload,
            objective=objective,
            tasks=tasks,
            scopes=scopes,
            contracts=contracts,
            previous=previous,
            observed_at=objective.updated_at,
            final=True,
        )
        if (
            final["assignments"] != previous["assignments"]
            or final["obligations"] != previous["obligations"]
        ):
            snapshot_key = f"plan-contract:snapshot:{objective.pk}"
            event_model.objects.using(alias).create(
                objective_record=objective,
                task_id=objective.origin_task_id,
                objective_key=snapshot_key,
                key=snapshot_key,
                kind="plan_updated",
                payload=final,
            )
            previous = final
        objective_model.objects.using(alias).filter(pk=objective.pk).update(
            plan_revision=previous["revision"]
        )
        fenced = []
        for run in (
            run_model.objects.using(alias)
            .filter(task__objective_record=objective)
            .order_by("created_at")
        ):
            action = action_model.objects.using(alias).filter(run=run).first()
            if admitted_effect(action, apps, alias):
                continue
            if run.state not in {"prepared", "calling", "answered", "invalid_response"}:
                continue
            fenced.append(
                {
                    "run": str(run.pk),
                    "state": run.state,
                    "packet_version": run.packet.get("version"),
                    "action": str(action.pk) if action else None,
                }
            )
            if run.state != "calling":
                run_model.objects.using(alias).filter(pk=run.pk).update(state="superseded")
        normalizations = []
        current_bindings = {item["task_id"] for item in previous["assignments"] if item["task_id"]}
        for identifier, task in tasks.items():
            if identifier in current_bindings:
                scope = scopes[identifier]
                grant = deepcopy(task.grant)
                grant["operations"] = scope["operations"]
                for name, value in scope["limits"].items():
                    original_value = grant.get(name, LIMITS.get(name, (None,))[0])
                    if value is not None and (
                        original_value is None or Decimal(str(original_value)) > Decimal(str(value))
                    ):
                        grant[name] = value
                for name in ("max_children", "decision_allowance"):
                    if grant.get(name, 0) > scope[name]:
                        grant[name] = scope[name]
                if grant != task.grant:
                    normalizations.append(
                        {
                            "task": identifier,
                            "original_grant": task.grant,
                            "normalized_grant": grant,
                            "changed_fields": sorted(
                                name
                                for name in grant.keys() | task.grant.keys()
                                if grant.get(name) != task.grant.get(name)
                            ),
                            "basis": {
                                "assignment": {
                                    "key": task.assignment_key,
                                    "revision": task.assignment_revision,
                                },
                                "catalogue_contract": "0132",
                                "objective": str(objective.pk),
                            },
                        }
                    )
                    task_model.objects.using(alias).filter(pk=task.pk).update(grant=grant)
            if task.state not in {"succeeded", "failed", "cancelled"}:
                task_model.objects.using(alias).filter(pk=task.pk).update(version=task.version + 1)
        event_model.objects.using(alias).create(
            objective_record=objective,
            task_id=objective.origin_task_id,
            objective_key=marker,
            key=marker,
            kind="plan_contract_migrated",
            payload={
                "revision": previous["revision"],
                "fenced_decisions": fenced,
                "grant_normalizations": normalizations,
                "source_events": [event.pk for event in events],
            },
        )


class Migration(migrations.Migration):
    dependencies = [("overbae", "0131_agent_objective_constraints")]
    operations = [migrations.RunPython(migrate, migrations.RunPython.noop)]
