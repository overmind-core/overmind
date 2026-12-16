import base64
import hashlib
import json
import uuid
from collections import defaultdict

from django.core.serializers.json import DjangoJSONEncoder
from django.db import migrations


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    task_model = apps.get_model("overbae", "AgentTask")
    objective_model = apps.get_model("overbae", "AgentObjective")
    event_model = apps.get_model("overbae", "AgentTaskEvent")
    membership_model = apps.get_model("overbae", "ProjectMembership")
    occurrence_model = apps.get_model("overbae", "AgentOccurrence")
    rows = {
        row.pk: row
        for row in task_model.objects.using(alias).select_related(
            "event", "created_by", "project", "agent", "chat"
        )
    }
    roots = {}
    members_by_root = defaultdict(list)
    for identifier, row in rows.items():
        chain, current = set(), row
        while current.parent_id:
            if current.pk in chain or current.parent_id not in rows:
                raise RuntimeError(f"Invalid retained agent ancestry at task {identifier}")
            chain.add(current.pk)
            parent = rows[current.parent_id]
            if parent.project_id != row.project_id:
                raise RuntimeError(f"Cross-project retained agent parent at task {identifier}")
            current = parent
        if (row.parent_id and row.root_id != current.pk) or (
            not row.parent_id and row.root_id not in {None, row.pk}
        ):
            raise RuntimeError(f"Contradictory retained agent root at task {identifier}")
        if row.event.project_id != row.project_id:
            raise RuntimeError(f"Cross-project retained agent event at task {identifier}")
        if row.created_by_id != current.created_by_id:
            raise RuntimeError(
                f"Contradictory retained agent initiating identity at task {identifier}"
            )
        if (
            row.agent_id
            and row.agent.project_id != row.project_id
            or row.chat_id
            and row.chat.project_id != row.project_id
        ):
            raise RuntimeError(f"Cross-project retained agent role or chat at task {identifier}")
        roots[identifier] = current.pk
        members_by_root[current.pk].append(identifier)

    for identifier in sorted(set(roots.values()), key=str):
        root = rows[identifier]
        membership = (
            membership_model.objects.using(alias)
            .filter(
                project_id=root.project_id,
                user_id=root.created_by_id,
                created_at__lte=root.created_at,
            )
            .first()
        )
        terminal = root.state in {"succeeded", "failed", "cancelled"}
        state = {
            "succeeded": "completed",
            "failed": "completed",
            "cancelled": "cancelled",
            "blocked": "paused",
            "waiting": "waiting",
            "running": "active",
            "queued": "active",
        }.get(root.state)
        if state is None or terminal and root.completed_at is None:
            raise RuntimeError(f"Incomplete retained agent disposition at task {identifier}")
        if not terminal and (
            not membership or not root.created_by.is_active or not root.project.is_active
        ):
            state = "paused"
        plan = (
            event_model.objects.using(alias)
            .filter(task_id=root.pk, kind="plan_updated")
            .order_by("-id")
            .first()
        )
        revision = plan.payload.get("revision", 0) if plan else 0
        if type(revision) is not int or revision < 0:
            raise RuntimeError(f"Invalid retained agent plan revision at task {identifier}")
        if root.objective_record_id:
            objective = objective_model.objects.using(alias).get(pk=root.objective_record_id)
            origin = rows.get(objective.origin_task_id)
            if (
                objective.project_id != root.project_id
                or origin is None
                or origin.project_id != root.project_id
                or origin.objective_record_id != objective.pk
                or origin.parent_id is not None
            ):
                raise RuntimeError(f"Contradictory retained objective at task {identifier}")
        else:
            objective = objective_model.objects.using(alias).create(
                id=uuid.uuid5(uuid.NAMESPACE_URL, f"overmind:objective:{root.pk}"),
                project_id=root.project_id,
                created_by_id=root.created_by_id,
                owner_membership=membership,
                request_key=f"retained:{root.pk}",
                fingerprint=root.fingerprint,
                goal=root.objective,
                grant=root.grant,
                state=state,
                outcome="achieved"
                if root.state == "succeeded"
                else "unmet"
                if root.state == "failed"
                else None,
                origin_task=root,
                active_episode=root if state in {"active", "waiting"} else None,
                plan_revision=revision,
                wait_conditions={"task": str(root.pk), "reason": root.result.get("reason")}
                if state == "paused"
                else {},
                completed_at=root.completed_at if terminal else None,
            )
            objective_model.objects.using(alias).filter(pk=objective.pk).update(
                created_at=root.created_at
            )
        members = members_by_root[root.pk]
        if any(rows[key].objective_record_id not in {None, objective.pk} for key in members):
            raise RuntimeError(f"Conflicting objective bindings in task tree {identifier}")
        if (
            event_model.objects.using(alias)
            .filter(task_id__in=members, objective_record__isnull=False)
            .exclude(objective_record=objective)
            .exists()
        ):
            raise RuntimeError(f"Conflicting event objective in task tree {identifier}")
        task_model.objects.using(alias).filter(pk__in=members).update(objective_record=objective)
        for key in members:
            if key != root.pk:
                task_model.objects.using(alias).filter(pk=key, assignment_key__isnull=True).update(
                    assignment_key="a" + base64.b32encode(key.bytes).decode().rstrip("=").lower(),
                    assignment_revision=1,
                )
        event_model.objects.using(alias).filter(task_id__in=members).update(
            objective_record=objective
        )
        for occurrence in (
            occurrence_model.objects.using(alias)
            .filter(task_id__in=members)
            .select_related("subscription")
        ):
            if occurrence.subscription.project_id != root.project_id:
                raise RuntimeError(f"Cross-project retained occurrence {occurrence.pk}")
            if occurrence.input_event_id:
                event = event_model.objects.using(alias).get(pk=occurrence.input_event_id)
                if (
                    occurrence.objective_record_id != objective.pk
                    or event.objective_record_id != objective.pk
                ):
                    raise RuntimeError(f"Conflicting retained occurrence input {occurrence.pk}")
                continue
            payload = {
                "historical": True,
                "occurrence": str(occurrence.pk),
                "subscription": str(occurrence.subscription_id),
                "source": occurrence.subscription.source,
                "source_id": occurrence.source_id,
                "payload": occurrence.payload,
            }
            fingerprint = hashlib.sha256(
                json.dumps(
                    {"kind": "input_retained", "payload": payload, "recipient": None},
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode()
            ).hexdigest()
            event = event_model.objects.using(alias).create(
                task=root,
                objective_record=objective,
                key=f"occurrence:{occurrence.pk}",
                objective_key=f"occurrence:{occurrence.pk}",
                kind="input_retained",
                payload={"input": payload, "fingerprint": fingerprint},
            )
            occurrence.objective_record = objective
            occurrence.input_event = event
            occurrence.save(using=alias, update_fields=["objective_record", "input_event"])

    for occurrence in (
        occurrence_model.objects.using(alias)
        .filter(task__isnull=True)
        .select_related("subscription", "objective_record", "input_event")
    ):
        if occurrence.objective_record_id is None and occurrence.input_event_id is None:
            continue
        if (
            occurrence.objective_record_id is None
            or occurrence.input_event_id is None
            or occurrence.objective_record.project_id != occurrence.subscription.project_id
            or occurrence.input_event.objective_record_id != occurrence.objective_record_id
            or occurrence.input_event.task.project_id != occurrence.subscription.project_id
        ):
            raise RuntimeError(f"Conflicting taskless occurrence input {occurrence.pk}")


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, cls=DjangoJSONEncoder, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def uuid_string(value):
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def permit_contract(value):
    fields = {
        "objective",
        "assignment_key",
        "assignment_revision",
        "authority_revision",
        "initiating_membership",
        "operation",
        "required_operations",
        "ownership",
        "source_fingerprint",
        "references",
    }
    if not isinstance(value, dict) or set(value) != fields:
        return False
    references, operations = value["references"], value["required_operations"]
    return (
        uuid_string(value["objective"])
        and uuid_string(value["initiating_membership"])
        and (value["assignment_key"] is None) == (value["assignment_revision"] is None)
        and (value["assignment_key"] is None or isinstance(value["assignment_key"], str))
        and (
            value["assignment_revision"] is None
            or type(value["assignment_revision"]) is int
            and value["assignment_revision"] >= 1
        )
        and type(value["authority_revision"]) is int
        and value["authority_revision"] >= 1
        and isinstance(value["operation"], str)
        and value["ownership"] in {"owner", "observer"}
        and isinstance(value["source_fingerprint"], str)
        and len(value["source_fingerprint"]) == 64
        and isinstance(operations, list)
        and 1 <= len(operations) <= 100
        and all(isinstance(item, str) for item in operations)
        and len(set(operations)) == len(operations)
        and isinstance(references, list)
        and 1 <= len(references) <= 100
        and all(
            isinstance(ref, dict)
            and set(ref) == {"kind", "id", "request_key", "fingerprint"}
            and isinstance(ref["kind"], str)
            and 1 <= len(ref["kind"]) <= 64
            and uuid_string(ref["id"])
            and (
                ref["request_key"] is None
                or isinstance(ref["request_key"], str)
                and len(ref["request_key"]) <= 255
            )
            and isinstance(ref["fingerprint"], str)
            and len(ref["fingerprint"]) == 64
            for ref in references
        )
        and len({(ref["kind"], ref["id"], ref["request_key"]) for ref in references})
        == len(references)
    )


def native_reference(kind, record, configuration, *, request_key=None):
    return {
        "kind": kind,
        "id": str(record.pk),
        "request_key": request_key,
        "fingerprint": digest(configuration),
    }


def cell_identity(cell):
    return {"id": str(cell.pk), "fingerprint": cell.fingerprint} if cell else None


def partition_references(action, records, apps, alias):
    plan = records[0]
    return [
        native_reference(
            "partition",
            plan,
            {
                "source": plan.source_cell_id,
                "source_fingerprint": plan.source_fingerprint,
                "recipe": plan.recipe,
            },
            request_key=plan.request_key,
        )
    ]


def workshop_references(action, records, apps, alias):
    work = records[0]
    return [
        native_reference(
            "workshop_task",
            work,
            {
                "dataset": work.dataset_id,
                "objective": work.objective,
                "mandate": work.execution_mandate,
            },
            request_key=work.request_key,
        )
    ]


def preparation_references(action, records, apps, alias):
    run = records[0]
    return [
        native_reference(
            "transformation_run",
            run,
            {
                "dataset": run.dataset_id,
                "source": run.source_id,
                "source_fingerprint": run.source_fingerprint,
                "mode": run.mode,
                "specification": run.specification,
                "pipeline": run.pipeline_id,
                "package": {
                    "id": run.pipeline.package_id,
                    "checksum": run.pipeline.package.sha256,
                    "manifest": run.pipeline.package.manifest,
                }
                if run.pipeline_id and run.pipeline.package_id
                else None,
                "steps": run.pipeline.steps if run.pipeline_id else None,
            },
            request_key=run.request_key,
        )
    ]


def training_references(action, records, apps, alias):
    job = records[0]
    return [
        native_reference(
            "training_run",
            job,
            {
                "project": job.project_id,
                "requested": job.requested_configuration,
                "dataset": job.dataset_id,
                "cell": cell_identity(job.cell),
                "validation_dataset": job.validation_dataset_id,
                "validation_cell": cell_identity(job.validation_cell),
                "eval_dataset": job.eval_dataset_id,
                "eval_cell": cell_identity(job.eval_cell),
                "group": job.group_id,
                "base_model": job.base_model,
                "provider": job.provider,
                "recipe": {
                    key: value
                    for key, value in job.hyperparameters.items()
                    if key != "context_length"
                },
                "validation_enabled": job.validation_enabled,
                "validation_split_ratio": job.validation_split_ratio,
                "split_method": job.split_method,
                "supervision_enabled": job.supervision_enabled,
                "eval_set": job.eval_set_id,
                "eval_judge_model": job.eval_judge_model,
                "benchmark_models": job.benchmark_models,
                "eval_incumbent_before": job.eval_incumbent_before,
                "eval_incumbent_after": job.eval_incumbent_after,
                "eval_model_before": job.eval_model_before,
                "eval_model_after": job.eval_model_after,
            },
            request_key=job.request_key,
        )
    ]


def comparison_references(action, records, apps, alias):
    plan = records[0]
    keys = {
        "purpose",
        "runtime",
        "suites",
        "participants",
        "baseline",
        "inference",
        "calibration_method",
        "temperatures",
        "bootstrap_samples",
        "seed",
        "logarithm_floor",
        "contamination_limits",
        "reuse",
    }
    jobs = (
        apps.get_model("overbae", "FinetuningJob")
        .objects.using(alias)
        .filter(
            project_id=plan.project_id,
            pk__in=[item["job"] for item in plan.config.get("participants", []) if item.get("job")],
        )
        .order_by("pk")
    )
    return [
        native_reference(
            "native_evaluation",
            plan,
            {
                "project": plan.project_id,
                "job": plan.job_id,
                "final_cell": cell_identity(plan.final_cell),
                "calibration_cell": cell_identity(plan.calibration_cell),
                "config": {key: value for key, value in plan.config.items() if key in keys},
                "checkpoints": [
                    {
                        "id": str(job.pk),
                        "base_model": job.base_model,
                        "artifact": job.result.get("artifact_identity"),
                        "provider_handle": job.remote_job_id,
                    }
                    for job in jobs
                ],
            },
            request_key=plan.request_key,
        )
    ]


def evaluation_references(action, records, apps, alias):
    return [
        native_reference(
            "evaluation_run",
            row,
            {
                "project": row.project_id,
                "request_fingerprint": row.request_fingerprint,
                "dataset": row.dataset_id,
                "cell": row.cell_id,
                "cell_fingerprint": row.cell.fingerprint if row.cell_id else None,
                "mode": row.mode,
                "judge_model": row.judge_model,
                "model_configuration": {
                    key: getattr(row.model_ref, key)
                    for key in ("provider", "model_id", "base_url", "api_key_ref", "params")
                }
                if row.model_ref_id
                else None,
                "model_ref": row.model_ref_id,
                "model_name": row.model_name,
                "params": row.params,
                "matrix": row.matrix,
                "judge_context": row.judge_context,
                "max_items": row.max_items,
                "sampling": row.sampling,
                "repair_source": row.repair_source_id,
                "repair_row": row.repair_row,
                "selected_indices": row.selected_indices,
                "group": row.group,
                "is_baseline": row.is_baseline,
            },
            request_key=row.request_key,
        )
        for row in records
    ]


NATIVE_FAMILIES = {
    "partition_dataset": (
        "DataPartitionPlan",
        "partition",
        "agent-partition:",
        partition_references,
    ),
    "assemble_dataset": ("WorkshopTask", "workshop", "agent-workshop:", workshop_references),
    "prepare_dataset": ("DatasetPipelineRun", "run", "agent-preparation:", preparation_references),
    "train_model": ("FinetuningJob", "job", "agent-training:", training_references),
    "benchmark_checkpoint": (
        "NativeEvaluationPlan",
        "evaluation",
        "agent-checkpoint:",
        comparison_references,
    ),
    "evaluate": ("EvalRun", "runs", "agent-evaluation:", evaluation_references),
    "repair_evaluation_cells": ("EvalRun", "runs", "agent-evaluation:", evaluation_references),
    "capture_selection": ("DatasetImport", "import", None, None),
    "capture_signal_traces": ("DatasetImport", "import", None, None),
}


class ConfigurationChangedError(Exception):
    def __init__(self, fields):
        self.fields = fields


def approved_configuration(action, records, actions, apps, alias):
    owner = action
    if action.operation in {"evaluate", "repair_evaluation_cells"}:
        key = records[0].request_key or ""
        if key.startswith("agent-evaluation:"):
            owner = actions[uuid.UUID(key[len("agent-evaluation:") :])]
    plan = owner.result.get("plan", {})
    if plan.get("fingerprint") != digest(
        {key: value for key, value in plan.items() if key != "fingerprint"}
    ):
        return False
    record = records[0]
    pairs = []
    required = set()
    operation = owner.operation
    if operation == "partition_dataset":
        if record.project_id != record.source_cell.dataset.project_id:
            raise RuntimeError(f"Cross-project partition source on action {action.pk}")
        required = {"source_cell", "source_fingerprint", "recipe", "name"}
        pairs = [
            (plan.get("source_cell"), str(record.source_cell_id)),
            (plan.get("source_fingerprint"), record.source_fingerprint),
            (plan.get("recipe"), record.recipe),
            (plan.get("name"), record.name),
            (record.source_fingerprint, record.source_cell.fingerprint),
            (record.project_id, record.source_cell.dataset.project_id),
        ]
    elif operation == "assemble_dataset":
        required = {"sources", "objective"}
        if not plan.get("sources") or any(
            set(pin) != {"cell", "fingerprint"} for pin in plan["sources"]
        ):
            return False
        sources = sorted(
            [
                {
                    "kind": "cell",
                    "id": pin["cell"],
                    "fingerprint": pin["fingerprint"],
                    "descendants": True,
                }
                for pin in plan["sources"]
            ],
            key=lambda item: (item["kind"], item["id"]),
        )
        mandate = {
            "authority": "act",
            "families": ["prepare", "read"],
            "experiment": None,
            "constraints": {},
            "sources": sources,
        }
        pairs = [
            (plan.get("objective"), record.objective),
            (mandate, record.execution_mandate),
            (digest(mandate), record.mandate_fingerprint),
        ]
        cells = (
            apps.get_model("overbae", "Cell")
            .objects.using(alias)
            .filter(
                pk__in=[pin["cell"] for pin in plan["sources"]],
                dataset__project_id=action.run.task.project_id,
            )
        )
        if {str(cell.pk): cell.fingerprint for cell in cells} != {
            pin["cell"]: pin["fingerprint"] for pin in plan["sources"]
        }:
            raise RuntimeError(f"Workshop sources differ from approved pins on action {action.pk}")
    elif operation == "prepare_dataset":
        required = {"source", "source_fingerprint", "mode", "runtime", "package_sha256"}
        if not record.pipeline_id or not record.pipeline.package_id:
            return False
        package = record.pipeline.package
        if any(
            project_id != action.run.task.project_id
            for project_id in (
                record.source.dataset.project_id,
                package.project_id,
                record.pipeline.project_id,
            )
        ):
            raise RuntimeError(f"Cross-project preparation source on action {action.pk}")
        required.update({"name", "output_schema", "python"})
        expected_steps = [
            {
                "id": "transform",
                "input": "source",
                "name": plan.get("name"),
                "entrypoint": "transform.py",
                "output_schema": plan.get("output_schema"),
                **({"public_columns": plan["public_columns"]} if "public_columns" in plan else {}),
                **({"consumer": plan["validate_for"]} if plan.get("validate_for") else {}),
            }
        ]
        specification = {
            "name": plan.get("name"),
            "provenance": "",
            "artifact_cell": "",
            "artifact_fingerprint": "",
            "mode": plan.get("mode"),
            "preview_rows": 100,
            "parameters": {},
            "binding_checkpoint": "",
            "context": {"agent_action": str(action.pk)},
        }
        pairs = [
            (expected_steps, package.manifest.get("steps")),
            (specification, record.specification),
            (record.source_fingerprint, record.source.fingerprint),
            (action.run.task.project_id, record.source.dataset.project_id),
            (action.run.task.project_id, package.project_id),
            (action.run.task.project_id, record.pipeline.project_id),
            (plan.get("source"), str(record.source_id)),
            (plan.get("source_fingerprint"), record.source_fingerprint),
            (plan.get("mode"), record.mode),
            (plan.get("package_sha256"), package.sha256),
            (plan.get("runtime"), package.manifest.get("runtime")),
            (record.pipeline.steps, package.manifest.get("steps")),
            (str(action.pk), record.specification.get("context", {}).get("agent_action")),
        ]
    elif operation == "train_model":
        required = {
            "cell",
            "dataset",
            "fingerprint_source",
            "model",
            "recipe",
            "runtime",
            "objective",
        }
        requested = record.requested_configuration
        selection, config = requested.get("selection", {}), requested.get("configuration", {})
        if not selection or not config or not requested.get("runtime"):
            return False
        if (
            requested.get("fingerprint")
            != hashlib.sha256(
                json.dumps(
                    {key: value for key, value in requested.items() if key != "fingerprint"},
                    sort_keys=True,
                ).encode()
            ).hexdigest()
        ):
            return False
        recipe = {**plan.get("recipe", {}), "objective": plan.get("objective")}
        if plan.get("objective") in {"decision_cross_entropy", "decision_supervised"}:
            recipe["packing"] = False
        monitoring = {
            "version": 1,
            "mode": "off",
            "initial": recipe.get("pre_training_baseline", True),
            "final": True,
            "loss_sample": 2048,
            "train_sample": 256,
            "seed": 42,
            "interval_steps": None,
            "target_seconds": 300,
            "overhead_fraction": 0.1,
            "max_checks": 12,
            "generation_every": 3,
            "generation": None,
            "selection": "last",
            "early_stopping": None,
            "failure_policy": "continue",
        }
        recipe["monitoring"] = {**monitoring, **recipe.get("monitoring", {})}
        pairs = [
            (plan.get("cell"), str(record.cell_id)),
            (plan.get("dataset"), str(record.dataset_id)),
            (plan.get("fingerprint_source"), record.cell.fingerprint if record.cell_id else None),
            (plan.get("model"), record.base_model),
            (plan.get("model"), config.get("base_model")),
            (plan.get("runtime"), requested.get("runtime")),
            (plan.get("cell"), selection.get("train_cell")),
            (plan.get("dataset"), selection.get("train_dataset")),
            (plan.get("fingerprint_source"), selection.get("train_fingerprint")),
            (recipe, config.get("hyperparameters")),
            (
                {k: v for k, v in recipe.items() if k != "context_length"},
                {k: v for k, v in record.hyperparameters.items() if k != "context_length"},
            ),
        ]
        if (
            record.validation_enabled
            or record.validation_dataset_id
            or record.validation_cell_id
            or record.eval_dataset_id
            or record.eval_cell_id
            or record.eval_set_id
            or record.eval_incumbent_before
            or record.eval_incumbent_after
            or record.eval_model_before
            or record.eval_model_after
            or record.split_method != "random"
            or record.validation_split_ratio != 0.2
        ):
            raise RuntimeError(f"Training effects exceed the approved plan on action {action.pk}")
    elif operation == "benchmark_checkpoint":
        required = {
            "job",
            "base_model",
            "checkpoint",
            "train_cell",
            "train_fingerprint",
            "held_out_cell",
            "held_out_fingerprint",
            "cases",
            "runtime",
            "baseline",
            "participants",
        }
        if not required.issubset(plan):
            return False
        jobs = apps.get_model("overbae", "FinetuningJob").objects.using(alias)
        job = jobs.filter(pk=plan["job"], project_id=action.run.task.project_id).first()
        if (
            not job
            or record.config.get("reuse")
            or any(member.get("kind") == "external" for member in plan["participants"])
        ):
            return False
        participants = []
        for member in plan["participants"]:
            if member.get("kind") not in {"foundation", "trained"} or member.get("job") != str(
                job.pk
            ):
                return False
            participants.append({**member, "model": job.base_model})
        pairs = [
            (plan["base_model"], job.base_model),
            (plan["checkpoint"], job.result.get("artifact_identity")),
            (plan["train_cell"], str(job.cell_id)),
            (plan["train_fingerprint"], job.cell.fingerprint if job.cell_id else None),
            (plan["held_out_cell"], str(record.final_cell_id)),
            (plan["held_out_fingerprint"], record.final_cell.fingerprint),
            (plan["cases"], record.final_cell.rows),
            (plan["runtime"], record.config.get("runtime")),
            (participants, record.config.get("participants")),
            (plan["baseline"], record.config.get("baseline")),
            (
                {
                    "final": {
                        "cell": str(record.final_cell_id),
                        "dataset": str(record.final_cell.dataset_id),
                        "fingerprint": record.final_cell.fingerprint,
                        "rows": record.final_cell.rows,
                    }
                },
                record.config.get("suites"),
            ),
            (None, record.job_id),
            (None, record.calibration_cell_id),
        ]
        fixed = {
            "purpose": "final",
            "inference": {
                "context_length": 8192,
                "batch_size": 64,
                "padded_tokens": 32768,
                "concurrency": 8,
            },
            "bootstrap_samples": 1000,
            "seed": 73491,
            "logarithm_floor": 1e-12,
            "calibration_method": None,
            "temperatures": [],
        }
        pairs.extend((value, record.config.get(key)) for key, value in fixed.items())
    elif operation == "evaluate":
        required = {"request", "cell_fingerprint", "criteria_fingerprint"}
        request = plan.get("request", {})
        if not {"project", "dataset", "cell", "targets", "judge_model"}.issubset(request):
            return False
        remaining = list(records)
        for target in request["targets"]:
            selected = [
                row
                for row in remaining
                if row.mode == target.get("mode")
                and row.model_name == target.get("model_name", "")
                and (str(row.model_ref_id) if row.model_ref_id else None) == target.get("model_ref")
                and row.is_baseline == target.get("is_baseline", False)
            ]
            if len(selected) != 1 or selected[0].model_ref_id:
                return False
            row = selected[0]
            remaining.remove(row)
            params = {
                **target.get("params", {}),
                **({"output_tokens": target["output_tokens"]} if "output_tokens" in target else {}),
                "label": target.get("label") or target.get("model_name") or target["mode"],
            }
            if row.judge_context or set(row.params) - set(params):
                return False
            pairs.extend(
                [
                    (request["project"], str(row.project_id)),
                    (request["dataset"], str(row.dataset_id)),
                    (request["cell"], str(row.cell_id)),
                    (params, row.params),
                    (request.get("eval_set"), str(row.eval_set_id) if row.eval_set_id else None),
                    (request["judge_model"], row.judge_model),
                    (request.get("max_items", 0), row.max_items),
                    (request.get("sampling", 1.0), row.sampling),
                    (plan.get("cell_fingerprint"), row.cell.fingerprint if row.cell_id else None),
                    (plan.get("criteria_fingerprint"), digest(row.matrix)),
                ]
            )
        if remaining:
            raise RuntimeError(
                f"Evaluation participants differ from approved request on action {action.pk}"
            )
    elif operation == "repair_evaluation_cells":
        required = {
            "run",
            "row_index",
            "criteria",
            "cell",
            "cell_fingerprint",
            "generation_fingerprint",
            "judge_fingerprint",
        }
        pairs = [
            (plan.get("run"), str(record.repair_source_id)),
            (plan.get("row_index"), record.repair_row),
            (plan.get("criteria"), record.matrix),
            (plan.get("cell"), str(record.cell_id)),
            (plan.get("cell_fingerprint"), record.cell.fingerprint if record.cell_id else None),
            (
                plan.get("generation_fingerprint"),
                digest(
                    [
                        record.repair_source.model_name,
                        record.repair_source.params,
                        record.repair_source.mode,
                    ]
                ),
            ),
            (plan.get("judge_fingerprint"), digest(record.judge_context)),
        ]
        if record.model_ref_id or record.repair_source.model_ref_id:
            return False
        pairs.append(("provided" if plan.get("mode") == "regrade" else "generate", record.mode))
    else:
        source = record.inputs.get("source", {})
        if not action.result.get("source_fingerprint"):
            return False
        required = {"operation", "project"}
        pairs = [
            (action.operation, plan.get("operation")),
            (str(action.run.task.project_id), plan.get("project")),
            (action.result.get("source_fingerprint"), digest(source)),
        ]
        if "traces" in source:
            required.add("trace_ids")
            if operation == "capture_selection":
                selected_ids = plan.get("selections") or [plan.get("selection")]
                selections = list(
                    apps.get_model("overbae", "AgentAction")
                    .objects.using(alias)
                    .filter(
                        pk__in=selected_ids,
                        run__task__project_id=action.run.task.project_id,
                        state="succeeded",
                    )
                )
                if len(selections) != len(selected_ids) or any(
                    not row.retained.get("trace_ids") for row in selections
                ):
                    return False
                pins = plan.get("selections")
                if not isinstance(pins, dict):
                    pins = {plan.get("selection"): plan.get("selection_fingerprint")}
                if any(not pins.get(str(row.pk)) for row in selections):
                    return False
                if any(pins[str(row.pk)] != row.retained.get("fingerprint") for row in selections):
                    raise ConfigurationChangedError(["plan.selection_fingerprint"])
                if not set(plan.get("trace_ids", [])).issubset(
                    {trace for row in selections for trace in row.retained["trace_ids"]}
                ):
                    raise RuntimeError(
                        f"Captured traces differ from approved selection on action {action.pk}"
                    )
            pairs.append((plan.get("trace_ids"), source["traces"].get("trace_ids")))
        elif plan.get("inputs_fingerprint"):
            rows = source.get("rows")
            if not isinstance(rows, list):
                return False
            if plan.get("model_actions"):
                if not all(
                    isinstance(row, dict) and row.get("source_model_action") for row in rows
                ):
                    return False
                selected_ids = plan.get("selections") or [plan.get("selection")]
                sources = list(
                    apps.get_model("overbae", "AgentAction")
                    .objects.using(alias)
                    .filter(
                        pk__in=selected_ids,
                        run__task__project_id=action.run.task.project_id,
                        state="succeeded",
                        operation="inspect_workload",
                    )
                )
                if len(sources) != len(selected_ids) or any(
                    not row.result.get("role") for row in sources
                ):
                    return False
                members = {
                    item.get("action")
                    for row in sources
                    for item in row.retained.get("requests", [])
                }
                if not set(plan["model_actions"]).issubset(members):
                    raise RuntimeError(
                        f"Captured calls differ from workload receipts on action {action.pk}"
                    )
                pairs.extend(
                    [
                        (plan.get("requests"), len(rows)),
                        (
                            sorted(plan["model_actions"]),
                            sorted(row["source_model_action"] for row in rows),
                        ),
                    ]
                )
            pairs.append((plan["inputs_fingerprint"], digest(source.get("rows"))))
        else:
            return False
    if not required.issubset(plan):
        return False
    differences = [
        index
        for index, (expected, actual) in enumerate(pairs)
        if digest(expected) != digest(actual)
    ]
    if differences:
        paths = {
            "train_model": [
                "cell",
                "dataset",
                "cell.fingerprint",
                "base_model",
                "requested.configuration.base_model",
                "requested.runtime",
                "requested.selection.train_cell",
                "requested.selection.train_dataset",
                "requested.selection.train_fingerprint",
                "requested.configuration.hyperparameters",
                "hyperparameters",
            ],
            "partition_dataset": [
                "source_cell",
                "source_fingerprint",
                "recipe",
                "name",
                "source_cell.fingerprint",
                "source_cell.project",
            ],
        }.get(operation)
        raise ConfigurationChangedError(
            [paths[i] if paths else f"configuration[{i}]" for i in differences]
        )
    return True


def native_backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    action_model = apps.get_model("overbae", "AgentAction")
    membership_model = apps.get_model("overbae", "ProjectMembership")
    actions = {
        a.pk: a
        for a in action_model.objects.using(alias)
        .filter(operation__in=NATIVE_FAMILIES)
        .select_related("run__task__objective_record")
    }
    bindings = {}
    for action in actions.values():
        task = action.run.task
        model, field, prefix, project_references = NATIVE_FAMILIES[action.operation]
        identity = action.result.get(field)
        ids = identity if isinstance(identity, list) else [identity] if identity else []
        query = apps.get_model("overbae", model).objects.using(alias)
        if ids:
            query = query.filter(pk__in=ids)
        elif prefix:
            query = query.filter(request_key=prefix + str(action.pk))
        else:
            query = query.filter(inputs__agent_action=str(action.pk))
        records = list(query.order_by("pk"))
        if not identity and not records:
            if action.native_state is not None:
                raise RuntimeError(f"Native action lost its retained identity: {action.pk}")
            continue
        reasons = ["retained_native_identity_unavailable"] if not identity else []
        if identity and {str(r.pk) for r in records} != set(ids):
            reasons.append("native_record_unavailable")
        if (
            action.result.get("authority") not in {"standing_policy", "task_grant"}
            and not apps.get_model("overbae", "AgentDecisionRequest")
            .objects.using(alias)
            .filter(action=action, state="answered", answer__approved=True)
            .exists()
        ):
            reasons.append("admission_authority_unavailable")
        owner = action.pk
        for record in records:
            project_id = (
                record.project_id if hasattr(record, "project_id") else record.dataset.project_id
            )
            if project_id != task.project_id:
                raise RuntimeError(f"Cross-project native record on action {action.pk}")
            if model == "EvalRun":
                if str(record.group) != action.result.get("group"):
                    raise RuntimeError(f"Conflicting evaluation group on action {action.pk}")
                key = record.request_key or ""
                candidate = uuid.UUID(key[len(prefix) :]) if key.startswith(prefix) else None
                if record == records[0]:
                    owner = candidate
                elif owner != candidate:
                    raise RuntimeError(f"Mixed evaluation ownership on action {action.pk}")
                if record.model_ref_id:
                    reasons.append("historical_model_configuration_unverified")
            elif prefix and record.request_key != prefix + str(action.pk):
                raise RuntimeError(f"Conflicting native request key on action {action.pk}")
            if model == "FinetuningJob" and record.group_id != action.pk:
                raise RuntimeError(f"Conflicting training group on action {action.pk}")
            if model == "WorkshopTask" and record.owner_action_id != action.pk:
                raise RuntimeError(f"Conflicting Workshop owner on action {action.pk}")
            if model == "DatasetImport" and (
                str(record.inputs.get("agent_action")) != str(action.pk)
                or str(record.inputs.get("user_id")) != str(task.created_by_id)
                or str(record.dataset_id) != action.result.get("dataset")
            ):
                raise RuntimeError(f"Conflicting capture owner on action {action.pk}")
        if owner and owner not in actions:
            raise RuntimeError(f"Missing canonical native owner for action {action.pk}")
        if action.result.get("owner") and str(owner) != action.result["owner"]:
            raise RuntimeError(f"Contradictory canonical native owner for action {action.pk}")
        if records:
            if project_references:
                references = project_references(action, records, apps, alias)
            else:
                landing = records[0]
                references = [
                    native_reference(
                        "dataset_import",
                        landing,
                        {"dataset": landing.dataset_id, "inputs": landing.inputs},
                    ),
                    native_reference("dataset", landing.dataset, {"import": landing.pk}),
                ]
        else:
            references = []
        required = {action.operation}
        if action.operation == "capture_selection":
            plan = action.result.get("plan", {})
            identifiers = plan.get("selections") or [plan.get("selection")]
            for identifier in identifiers:
                seen = set()
                while identifier and identifier not in seen:
                    seen.add(identifier)
                    source = (
                        action_model.objects.using(alias)
                        .filter(
                            pk=identifier, run__task__project_id=task.project_id, state="succeeded"
                        )
                        .first()
                    )
                    if not source:
                        reasons.append("source_receipt_unavailable")
                        break
                    if source.operation == "inspect_receipt":
                        identifier = source.result.get("id")
                        continue
                    if source.operation not in {
                        "inspect_workload",
                        "inspect_trace_evidence",
                        "inspect_signals",
                        "select_trace_cases",
                    }:
                        reasons.append("source_authority_unverified")
                    required.add(source.operation)
                    break
                else:
                    reasons.append("source_receipt_cycle_or_missing")
        objective = task.objective_record
        snapshot = action.dispatch_snapshot
        membership = (
            membership_model.objects.using(alias)
            .filter(
                pk=snapshot.get("initiating_membership", objective.owner_membership_id),
                project_id=task.project_id,
                user_id=task.created_by_id,
                created_at__lte=action.created_at,
            )
            .first()
        )
        packet = action.run.packet
        schema = action.run.call_metrics.get("tool_catalogue_fingerprint")
        shared = packet.get("context", {}).get("shared_plan", {})
        if not membership:
            reasons.append("initiating_membership_unavailable")
        if (
            not schema
            or not isinstance(packet.get("version"), int)
            or not isinstance(shared.get("revision"), int)
        ):
            reasons.append("dispatch_contract_unavailable")
        if not action.result.get("plan"):
            reasons.append("source_plan_unavailable")
        if objective.request_key != f"retained:{objective.origin_task_id}" and not snapshot:
            reasons.append("original_authority_revision_unavailable")
        if snapshot:
            if (
                snapshot.get("objective") != str(objective.pk)
                or snapshot.get("assignment_key") != task.assignment_key
                or snapshot.get("assignment_revision") != task.assignment_revision
                or type(snapshot.get("authority_revision")) is not int
                or snapshot["authority_revision"] < 1
            ):
                raise RuntimeError(f"Contradictory dispatch snapshot on action {action.pk}")
            if not snapshot.get("initiating_membership"):
                reasons.append("snapshot_membership_unavailable")
        prior = action.retained.get("native_permit")
        if prior:
            if not permit_contract(prior):
                raise RuntimeError(f"Malformed retained native permit on action {action.pk}")
            expected_owner = "owner" if owner == action.pk else "observer"
            expected_ids = {str(record.pk) for record in records}
            if model == "DatasetImport" and records:
                expected_ids.add(str(records[0].dataset_id))
            if (
                prior.get("objective") != str(objective.pk)
                or prior.get("operation") != action.operation
                or prior.get("assignment_key") != task.assignment_key
                or prior.get("assignment_revision") != task.assignment_revision
                or prior.get("ownership") != expected_owner
                or action.native_owner_id != (owner if owner != action.pk else None)
                or type(prior.get("authority_revision")) is not int
                or prior["authority_revision"] < 1
                or not prior.get("initiating_membership")
                or len(prior.get("source_fingerprint", "")) != 64
                or not prior.get("references")
                or {r.get("id") for r in prior["references"]} != expected_ids
                or any(
                    set(r) != {"kind", "id", "request_key", "fingerprint"}
                    or len(r.get("fingerprint", "")) != 64
                    for r in prior["references"]
                )
                or sorted(prior.get("required_operations", [])) != sorted(required)
                or snapshot
                and prior["authority_revision"] != snapshot["authority_revision"]
                or snapshot.get("initiating_membership")
                and prior["initiating_membership"] != snapshot["initiating_membership"]
                or {(r["kind"], r["id"], r["request_key"]) for r in prior["references"]}
                != {(r["kind"], r["id"], r["request_key"]) for r in references}
            ):
                raise RuntimeError(f"Contradictory retained native permit on action {action.pk}")
            current_source = digest(
                {
                    "plan": action.result.get("plan"),
                    "staged_source": action.result.get("source_fingerprint"),
                }
            )
            if prior["references"] != references or prior["source_fingerprint"] != current_source:
                action.retained = {
                    **action.retained,
                    "native_migration": {
                        "disposition": "unavailable",
                        "reasons": ["historical_configuration_changed"],
                        "changed_fields": [
                            "native_permit.references",
                            "native_permit.source_fingerprint",
                        ],
                        "known_records": [{"model": model, "id": str(r.pk)} for r in records],
                        "known_references": references,
                    },
                }
                action.native_claim_token = action.native_lease_until = (
                    action.native_next_attempt_at
                ) = None
                action.native_state = action.native_state or "submission_unknown"
                action.save(
                    using=alias,
                    update_fields=[
                        "retained",
                        "native_claim_token",
                        "native_lease_until",
                        "native_next_attempt_at",
                        "native_state",
                    ],
                )
            elif action.native_state is None:
                action.native_state = "submission_unknown"
                action.native_deadline = action.native_deadline or task.deadline
                action.native_claim_token = action.native_lease_until = None
                action.native_next_attempt_at = action.created_at
                action.save(
                    using=alias,
                    update_fields=[
                        "native_state",
                        "native_deadline",
                        "native_claim_token",
                        "native_lease_until",
                        "native_next_attempt_at",
                    ],
                )
            bindings[action.pk] = (action, prior["references"], owner, [], True)
            continue
        changed_fields = []
        if records:
            try:
                if not approved_configuration(action, records, actions, apps, alias):
                    reasons.append("approved_configuration_unavailable")
            except ConfigurationChangedError as error:
                reasons.append("historical_configuration_changed")
                changed_fields = error.fields
        bindings[action.pk] = (action, references, owner, reasons, False)
        action.native_deadline = action.native_deadline or task.deadline
        action.native_claim_token = action.native_lease_until = action.native_next_attempt_at = None
        states = {getattr(record, "state", getattr(record, "status", None)) for record in records}
        disposition = action.result.get("state")
        complete_identity = {str(record.pk) for record in records} == set(ids)
        terminal = None
        if complete_identity and action.state in {"succeeded", "failed"}:
            if disposition in {"completed", "captured"} and states.issubset(
                {"completed", "complete", "succeeded"}
            ):
                terminal = "succeeded"
            elif disposition == "failed" and states == {"failed"}:
                terminal = "failed"
            elif (
                disposition == "cancelled"
                and states == {"cancelled"}
                and action.retained.get("native_observation", {}).get("cancellation_acknowledged")
                is True
            ):
                terminal = "cancelled"
        action.native_state = terminal or "submission_unknown"
        if reasons:
            action.retained = {
                **action.retained,
                "native_migration": {
                    "disposition": "unavailable",
                    "reasons": sorted(set(reasons)),
                    "known_records": [{"model": model, "id": str(r.pk)} for r in records],
                    "known_references": references,
                    "changed_fields": changed_fields,
                },
            }
        else:
            action.dispatch_snapshot = snapshot or {
                "objective": str(objective.pk),
                "authority_revision": 1,
                "initiating_membership": str(membership.pk),
                "assignment_key": task.assignment_key,
                "assignment_revision": task.assignment_revision,
                "task_version": packet["version"],
                "plan_revision": shared["revision"],
                "source_bindings": objective.source_bindings,
                "tool_catalogue_fingerprint": schema,
            }
            action.retained = {
                **action.retained,
                "native_permit": {
                    "objective": str(objective.pk),
                    "assignment_key": task.assignment_key,
                    "assignment_revision": task.assignment_revision,
                    "authority_revision": action.dispatch_snapshot["authority_revision"],
                    "initiating_membership": str(membership.pk),
                    "operation": action.operation,
                    "required_operations": sorted(required),
                    "ownership": "owner" if owner == action.pk else "observer",
                    "source_fingerprint": digest(
                        {
                            "plan": action.result["plan"],
                            "staged_source": action.result.get("source_fingerprint"),
                        }
                    ),
                    "references": references,
                },
                "native_observation": {"attachment": "active"},
                "native_migration": {"disposition": "bound", "historical": True},
            }
            if terminal is None:
                action.native_next_attempt_at = action.created_at
        action.save(
            using=alias,
            update_fields=[
                "retained",
                "dispatch_snapshot",
                "native_deadline",
                "native_state",
                "native_claim_token",
                "native_lease_until",
                "native_next_attempt_at",
            ],
        )
    for action, references, owner, _reasons, preserved in bindings.values():
        if (
            action.operation in {"evaluate", "repair_evaluation_cells"}
            and owner
            and "native_record_unavailable" not in _reasons
        ):
            owner_action = actions[owner]
            peers = list(
                apps.get_model("overbae", "EvalRun")
                .objects.using(alias)
                .filter(request_key="agent-evaluation:" + str(owner))
                .order_by("pk")
            )
            if (
                owner_action.operation not in {"evaluate", "repair_evaluation_cells"}
                or {str(row.pk) for row in peers} != set(owner_action.result.get("runs", []))
                or any(
                    str(row.group) != owner_action.result.get("group")
                    or row.triggered_by_id != owner_action.run.task.created_by_id
                    for row in peers
                )
            ):
                raise RuntimeError(
                    f"Incomplete canonical evaluation identity for action {action.pk}"
                )
            owner_plan = owner_action.result.get("plan", {})
            if owner_action.operation == "evaluate":
                requested = hashlib.sha256(
                    json.dumps(
                        owner_plan.get("request"),
                        sort_keys=True,
                        separators=(",", ":"),
                        default=str,
                    ).encode()
                ).hexdigest()
                if any(row.request_fingerprint != requested for row in peers):
                    raise RuntimeError(
                        f"Canonical evaluation request differs for action {action.pk}"
                    )
            elif any(
                str(row.repair_source_id) != owner_plan.get("run")
                or row.repair_row != owner_plan.get("row_index")
                or row.matrix != owner_plan.get("criteria")
                for row in peers
            ):
                raise RuntimeError(f"Canonical repair source differs for action {action.pk}")
        if owner and owner != action.pk:
            canonical = bindings.get(owner)
            if (
                canonical is None
                or canonical[2] != owner
                or canonical[0].run.task.project_id != action.run.task.project_id
            ):
                raise RuntimeError(f"Invalid canonical native owner for action {action.pk}")
            if references and canonical[1] and references != canonical[1]:
                raise RuntimeError(f"Different native references for observer {action.pk}")
            if preserved and action.native_owner_id != owner:
                raise RuntimeError(f"Retained observer owner differs for action {action.pk}")
            if not preserved:
                action.native_owner_id = owner
                action.save(using=alias, update_fields=["native_owner"])


class Migration(migrations.Migration):
    dependencies = [("overbae", "0129_agent_objective_runtime")]
    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
        migrations.RunPython(native_backfill, migrations.RunPython.noop),
    ]
