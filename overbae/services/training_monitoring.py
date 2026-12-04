import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import PurePosixPath
from uuid import UUID

import jsonschema
import modal
from asgiref.sync import async_to_sync
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone

from modal_shared.decisions import DECISION_OBJECTIVES
from modal_shared.training_monitoring import capabilities as provider_capabilities
from modal_shared.training_monitoring import fingerprint, resolve_policy
from overbae.models import FinetuningJob, TrainingCheckpoint, TrainingValidationRun
from overbae.services import (
    operational_progress,
    research_wakes,
    training_experience,
    training_quality,
)
from overbae.services.training_release import for_job as job_release

TERMINAL = {"completed", "failed", "interrupted", "skipped"}


def capabilities(provider, objective):
    available = provider_capabilities(provider)
    if objective in DECISION_OBJECTIVES:
        available["generation_checks"] = []
    available["selection"] = ["last", "development_loss"] if available["loss_metrics"] else ["last"]
    if available["generation_checks"]:
        available["selection"].append("generation")
    available["measurement"] = (
        "native_probabilities" if objective in DECISION_OBJECTIVES else "assistant_tokens"
    )
    return available


@transaction.atomic
def save_plan(job, plan):
    current = FinetuningJob.objects.select_for_update().get(pk=job.pk)
    expected = (current.hyperparameters or {}).get("monitoring")
    if (
        plan["policy"] != expected
        or fingerprint({"policy": expected, "probes": plan["probes"]}) != plan["identity"]
    ):
        raise ValueError("The prepared monitoring manifest does not match the frozen recipe")
    existing = (current.progress or {}).get("monitoring_manifest")
    if existing:
        if existing["identity"] != plan["identity"]:
            raise ValueError("The prepared monitoring manifest changed")
        return
    path = default_storage.save(
        f"training-monitoring/{job.pk}/{plan['identity']}.json",
        ContentFile(json.dumps(plan).encode()),
    )
    summary = {
        name: {key: value for key, value in probe.items() if key not in {"indices", "identities"}}
        for name, probe in plan["probes"].items()
    }
    FinetuningJob.objects.filter(pk=job.pk).update(
        progress={
            **(current.progress or {}),
            "monitoring_manifest": {"path": path, "identity": plan["identity"], "probes": summary},
        }
    )


def frozen_probe(job, probe):
    saved = (job.progress or {}).get("monitoring_manifest")
    if not saved:
        return None
    with default_storage.open(saved["path"], "rb") as stream:
        plan = json.load(stream)
    if fingerprint({"policy": plan["policy"], "probes": plan["probes"]}) != saved["identity"]:
        raise ValueError("Stored monitoring manifest checksum mismatch")
    selected = plan["probes"].get(probe)
    if not selected:
        raise ValueError("This probe was not requested")
    return selected


def probe_membership(job, probe, *, sample_fingerprint):
    try:
        selected = frozen_probe(job, probe)
        if not selected or selected["fingerprint"] != sample_fingerprint:
            return None
        identities = selected["identities"]
        if fingerprint(identities) != sample_fingerprint or selected["indices"] != [
            item["index"] for item in identities
        ]:
            return None
        # Materialization retains the immutable development selection's order and duplicates.
        return fingerprint(selected["indices"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def probe_rows(job, probe, *, offset=0, limit=25):
    selected = frozen_probe(job, probe)
    if selected is None:
        return {"available": False, "count": 0, "items": [], "next_offset": None}
    rows = selected["identities"]
    return {
        "available": True,
        "count": len(rows),
        "items": rows[offset : offset + limit],
        "next_offset": offset + limit if offset + limit < len(rows) else None,
        "sha256": selected["fingerprint"],
        "metadata": job.progress["monitoring_manifest"]["probes"][probe],
    }


def resolve(hyperparameters, *, has_development, provider, monitoring=None):
    supplied = monitoring if monitoring is not None else hyperparameters.get("monitoring")
    value = dict(supplied) if isinstance(supplied, dict) else supplied
    native = hyperparameters.get("objective") in DECISION_OBJECTIVES
    if native:
        if value is None:
            value = {} if has_development else {"mode": "off"}
        if not isinstance(value, dict):
            raise ValueError("monitoring must be an object")
        # The trainer measures the untrained model unless told not to, and refuses a policy
        # whose initial check disagrees with that.
        baseline = hyperparameters.get("pre_training_baseline", True)
        if type(baseline) is not bool:
            raise ValueError("pre_training_baseline must be a boolean")
        if "initial" in value and value["initial"] != baseline:
            raise ValueError(
                "monitoring.initial is the pre-training baseline check and follows "
                f"pre_training_baseline, which is {str(baseline).lower()}. Set "
                "pre_training_baseline to change it and leave monitoring.initial out."
            )
        value["initial"] = baseline
        checkpoint = hyperparameters.get("checkpoint_policy")
        if checkpoint:
            if "selection" in value and value["selection"] != checkpoint["selection"]:
                raise ValueError("Monitoring and native checkpoint selection conflict")
            value["selection"] = checkpoint["selection"]
    policy = resolve_policy(value, has_development=has_development, provider=provider)
    generation = policy["generation"]
    if (
        generation
        and generation["kind"]
        not in capabilities(provider, hyperparameters.get("objective"))["generation_checks"]
    ):
        if native:
            raise ValueError("Native decisions use probability metrics, not generation probes")
        raise ValueError(f"{provider} generation evidence collection is not qualified; use Modal")
    if generation and generation["kind"] == "json_schema":
        schema = generation["schema"]
        try:
            jsonschema.validators.validator_for(schema).check_schema(schema)
        except jsonschema.SchemaError as exc:
            raise ValueError(f"Invalid generation schema: {exc.message}") from exc
        pending = [schema]
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                for key, value in item.items():
                    if key in {"$ref", "$dynamicRef"} and not value.startswith("#"):
                        raise ValueError("Generation schema references must be local")
                    pending.append(value)
            elif isinstance(item, list):
                pending.extend(item)
    return policy


def _timestamp(value):
    return datetime.fromtimestamp(value, UTC) if value is not None else None


def _iso(value):
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


def _record_check(job, check):
    assessment = training_quality.assessment(job, check)
    if assessment is not None:
        check.facts = {**check.facts, "assessment": assessment}
    operation = operational_progress.record(
        job.project_id,
        "training_validation",
        check.id,
        check.attempt,
        stage=check.stream,
        status={"completed": "complete", "interrupted": "cancelled", "skipped": "complete"}.get(
            check.state, check.state
        ),
        completed=check.coverage.get("scored"),
        total=check.coverage.get("expected"),
        unit="rows",
        source_at=check.observed_at,
        facts={
            "check_id": str(check.pk),
            "sample_fingerprint": check.sample_fingerprint,
            "policy_fingerprint": check.policy_fingerprint,
            "trained_steps": check.step,
            "finding_count": len(check.facts.get("findings") or [])
            + len((assessment or {}).get("findings") or []),
            "error_code": check.failure.get("code"),
            "telemetry_scope": "development measurement",
        },
    )
    check.facts = {**check.facts, "operation_id": str(operation.pk)}


@transaction.atomic
def ingest(job, payload):
    FinetuningJob.objects.select_for_update().get(pk=job.pk)
    for record in payload.get("checks", []):
        state = record["state"]
        if state not in TERMINAL | {"running", "queued"}:
            raise ValueError("Invalid training check state")
        artifact = record.get("artifact") or {}
        examples_data = artifact.get("examples")
        if examples_data is not None and fingerprint(examples_data) != artifact.get("sha256"):
            raise ValueError("Training check evidence checksum mismatch")
        digest = fingerprint(
            {
                **{k: v for k, v in record.items() if k not in {"observed_at", "artifact"}},
                "artifact": {k: v for k, v in artifact.items() if k != "examples"},
            }
        )
        check = job.validation_runs.filter(key=record["key"]).first()
        previous_state = check.state if check else None
        previous_delivery = (check.facts.get("delivery") or {}) if check else {}
        previous_assessment = check.facts.get("assessment") if check else None
        if check is not None and check.state in TERMINAL:
            interrupted_locally = check.state == "interrupted" and check.failure.get("code") in {
                "cancelled",
                "failed",
                "error",
            }
            if state not in TERMINAL:
                continue
            if not interrupted_locally and check.receipt_fingerprint != digest:
                raise ValueError("Completed training check changed")
            if not interrupted_locally and not (examples_data is not None and not check.evidence):
                assessment = training_quality.assessment(job, check)
                if assessment is not None and assessment != previous_assessment:
                    _record_check(job, check)
                    check.save(update_fields=["facts"])
                continue
        values = {
            "attempt": record["attempt"],
            "stream": record["stream"],
            "step": record["step"],
            "state": state,
            "policy_fingerprint": record["policy_fingerprint"],
            "sample_fingerprint": record["sample_fingerprint"],
            "receipt_fingerprint": digest,
            "started_at": _timestamp(record.get("started_at")),
            "observed_at": _timestamp(record.get("observed_at")),
            "completed_at": _timestamp(record.get("observed_at")) if state in TERMINAL else None,
            "metrics": record.get("metrics", {}),
            "coverage": record.get("coverage", {}),
            "failure": record.get("error", {}),
            "facts": {
                **{
                    key: value
                    for key, value in record.get("facts", {}).items()
                    if key != "assessment"
                },
                **({"assessment": previous_assessment} if previous_assessment else {}),
            },
            "evidence_sha256": artifact.get("sha256", ""),
        }
        check, _ = TrainingValidationRun.objects.update_or_create(
            job=job, key=record["key"], defaults=values
        )
        _record_check(job, check)
        training_experience.check_received(
            job, check, previous_state, previous_delivery, timing=payload
        )
        check.save(update_fields=["facts"])
        if (
            record["stream"] == "development"
            and state in TERMINAL
            and (
                previous_state != state
                or check.receipt_fingerprint != previous_delivery.get("fingerprint")
            )
        ):
            research_wakes.training(job.pk)
        if examples_data is not None:
            check.evidence.save(
                f"{check.id}-{artifact['sha256']}.json",
                ContentFile(json.dumps(examples_data, ensure_ascii=False).encode()),
                save=False,
            )
            check.evidence_sha256 = artifact["sha256"]
            check.save(update_fields=["evidence", "evidence_sha256"])
    for record in payload.get("checkpoints", []):
        manifest = record["manifest"]
        if fingerprint(manifest) != record["identity"]:
            raise ValueError("Checkpoint manifest checksum mismatch")
        checkpoint, created = TrainingCheckpoint.objects.get_or_create(
            job=job,
            key=record["key"],
            defaults={
                "attempt": record["attempt"],
                "step": record["step"],
                "state": record["state"],
                "identity": record["identity"],
                "manifest": manifest,
                "verification": record.get("verification", {}),
                "metrics": record.get("metrics", {}),
                "selected": record.get("selected", False),
            },
        )
        if not created and checkpoint.identity != record["identity"]:
            raise ValueError("Retained checkpoint identity changed")
        training_experience.checkpoint_received(job, checkpoint, record, created=created)
        if not created:
            TrainingCheckpoint.objects.filter(pk=checkpoint.pk).update(
                state=record["state"],
                verification=record.get("verification", {}),
                selected=record.get("selected", False),
            )


@transaction.atomic
def interrupt(job, *, reason):
    FinetuningJob.objects.select_for_update().get(pk=job.pk)
    pending = list(job.validation_runs.exclude(state__in=TERMINAL))
    job.validation_runs.exclude(state__in=TERMINAL).update(
        state="interrupted",
        completed_at=timezone.now(),
        failure={"code": reason, "message": "Training ended before this check completed"},
    )
    for check in pending:
        previous_state = check.state
        check.refresh_from_db(fields=["state", "completed_at", "failure"])
        training_experience.check_received(
            job, check, previous_state, check.facts.get("delivery") or {}
        )
        check.save(update_fields=["facts"])


def _pending_evidence(job, payload):
    if job.provider != "modal":
        return []
    known = set(job.validation_runs.exclude(evidence="").values_list("key", flat=True))
    return [
        check
        for check in payload.get("checks", [])
        if check.get("artifact") and check["key"] not in known and check["state"] in TERMINAL
    ]


async def _read_evidence(environment, run_id, path, *, volume_name="overmind-sft", directory=None):
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]+", run_id)
        or not path
        or PurePosixPath(path).name != path
        or path in {".", ".."}
    ):
        raise ValueError("Invalid monitoring artifact path")
    # Read the sealed artifact once; paged worker calls reread the whole file per page.
    async with asyncio.timeout(30):
        volume = modal.Volume.from_name(volume_name, environment_name=environment)
        chunks = [
            chunk
            async for chunk in volume.read_file.aio(f"{directory or f'/runs/{run_id}'}/{path}")
        ]
    return json.loads(b"".join(chunks))


def collect(job, payload):
    pending = _pending_evidence(job, payload)
    if not pending:
        return payload
    release = job_release(job)
    for check in pending:
        artifact = check["artifact"]
        source = {}
        run_id = job.remote_job_id.split(":", 1)[0]
        if job.remote_job_id.startswith("training:"):
            execution = job.executions.get(generation=check["attempt"])
            run_id = execution.submission["run_id"]
            source = {"volume_name": execution.submission["volume"], "directory": "/workspace"}
        saved = async_to_sync(_read_evidence)(
            release["environment"], run_id, artifact["path"], **source
        )
        if saved["sha256"] != artifact["sha256"]:
            raise ValueError("Training evidence changed during collection")
        artifact["examples"] = saved["examples"]
        # Commit each verified check so a later unavailable file cannot lose progress.
        ingest(job, {"checks": [check]})
    return payload


def observe(job, payload, *, collect_examples=False):
    ingest(job, payload)
    summary = {
        key: payload.get(key)
        for key in (
            "policy_fingerprint",
            "schedule",
            "schedule_decisions",
            "selected_checkpoint",
            "monitoring_seconds",
            "optimizer_seconds",
            "stop_reason",
            "numerical_health",
        )
    }
    try:
        if collect_examples:
            collect(job, payload)
        summary["collection"] = {
            "state": "pending" if _pending_evidence(job, payload) else "observed",
            "observed_at": timezone.now().isoformat(),
        }
    except Exception as exc:
        summary["collection"] = {
            "state": "unavailable",
            "observed_at": timezone.now().isoformat(),
            "error": str(exc),
            "impact": "Metrics retained; some evidence unavailable",
        }
    return summary


def snapshot(job, *, offset=0, limit=25):
    checks = job.validation_runs.order_by("step", "attempt", "created_at")
    count = checks.count()
    entries = list(checks[offset : offset + limit])
    return {
        "job_id": str(job.id),
        "policy": (job.hyperparameters or {}).get("monitoring"),
        "status": job.status,
        "count": count,
        "current": (job.progress or {}).get("monitoring") or {},
        "probes": ((job.progress or {}).get("monitoring_manifest") or {}).get("probes", {}),
        "next_offset": offset + limit if offset + limit < count else None,
        "checks": [
            {
                "id": str(check.id),
                "key": check.key,
                "state": check.state,
                "step": check.step,
                "attempt": check.attempt,
                "stream": check.stream,
                "policy_fingerprint": check.policy_fingerprint,
                "sample_fingerprint": check.sample_fingerprint,
                "started_at": _iso(check.started_at),
                "observed_at": _iso(check.observed_at),
                "completed_at": _iso(check.completed_at),
                "metrics": check.metrics,
                "coverage": check.coverage,
                "facts": check.facts,
                "error": check.failure,
                "evidence_available": bool(check.evidence),
                "evidence_sha256": check.evidence_sha256,
            }
            for check in entries
        ],
        "checkpoints": list(
            job.retained_checkpoints.order_by("step", "attempt").values(
                "id",
                "key",
                "attempt",
                "step",
                "state",
                "identity",
                "manifest",
                "verification",
                "metrics",
                "selected",
            )
        ),
        "limitations": [
            "Development checks inform progress, not final generalisation.",
            "No monitoring records does not establish that a model is improving.",
        ],
    }


def overview(job, *, offset=0, limit=25):
    detail = snapshot(job, offset=offset, limit=limit)
    for collection in ("checks", "checkpoints"):
        for entry in detail[collection]:
            paths = [("metrics", "categorical_families")]
            if collection == "checks":
                assessment = (entry.get("facts") or {}).get("assessment") or {}
                if assessment.get("source") == "recorded_native_categorical_metrics":
                    paths.extend(
                        ("facts", "assessment", key) for key in ("comparisons", "findings")
                    )
            for path in paths:
                parent = entry
                for segment in path[:-1]:
                    parent = parent.get(segment) or {}
                value = parent.get(path[-1])
                if not isinstance(value, (dict, list)):
                    continue
                del parent[path[-1]]
                entry.setdefault("collections", []).append(
                    {
                        "field": f"/{collection}/{entry['id']}/{'/'.join(path)}",
                        "count": len(value),
                        "type": "object" if isinstance(value, dict) else "array",
                        "sha256": fingerprint(value),
                    }
                )
    return detail


def field_page(job, field, *, offset=0, limit=25):
    if not field.startswith("/") or re.search(r"~(?![01])", field):
        raise ValueError("Expected a retained receipt JSON Pointer")
    parts = [part.replace("~1", "/").replace("~0", "~") for part in field[1:].split("/")]
    if len(parts) < 3:
        raise ValueError("Select a field within a check or checkpoint")
    collection, identity, name, *segments = parts
    if collection == "checks" and name in {"metrics", "facts", "coverage", "error"}:
        receipt = job.validation_runs.filter(pk=UUID(identity)).first()
        name = "failure" if name == "error" else name
    elif collection == "checkpoints" and name in {"metrics", "manifest", "verification"}:
        receipt = job.retained_checkpoints.filter(pk=UUID(identity)).first()
    else:
        raise ValueError("Unknown retained receipt field")
    if receipt is None:
        raise ValueError("Receipt not found in this job")
    value = getattr(receipt, name)
    for segment in segments:
        if isinstance(value, dict) and segment in value:
            value = value[segment]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", segment):
            index = int(segment)
            if index >= len(value):
                raise ValueError("Receipt array index is out of range")
            value = value[index]
        else:
            raise ValueError("Receipt field does not exist")
    if isinstance(value, dict):
        keys = sorted(value)
        count, kind = len(keys), "object"
        items = [{"key": key, "value": value[key]} for key in keys[offset : offset + limit]]
    elif isinstance(value, list):
        count, kind = len(value), "array"
        items = value[offset : offset + limit]
    else:
        count, kind = 1, "scalar"
        items = [value][offset : offset + limit]
    return {
        "available": True,
        "count": count,
        "items": items,
        "next_offset": offset + limit if offset + limit < count else None,
        "sha256": fingerprint(value),
        "metadata": {"field": field, "type": kind},
    }


def summary(job):
    check = job.validation_runs.order_by("-attempt", "-step", "-created_at").first()
    generated = (
        job.validation_runs.filter(metrics__generation__isnull=False)
        .exclude(metrics__generation=None)
        .order_by("-attempt", "-step", "-created_at")
        .first()
    )
    selected = job.retained_checkpoints.filter(selected=True).first()
    decision = (
        job.validation_runs.filter(metrics__decisions__isnull=False)
        .exclude(metrics__decisions=None)
        .order_by("-attempt", "-step", "-created_at")
        .first()
    )
    generation = (check.metrics.get("generation") or {}) if check else {}
    execution = job.executions.order_by("-generation").first()
    return {
        "agent": execution.monitoring if execution else None,
        "policy": (job.hyperparameters or {}).get("monitoring"),
        "check_count": job.validation_runs.count(),
        "latest_decision_check": {
            "id": str(decision.pk),
            "state": decision.state,
            "step": decision.step,
            "attempt": decision.attempt,
            "stream": decision.stream,
            "observed_at": _iso(decision.observed_at),
            "sample_fingerprint": decision.sample_fingerprint,
            "metrics": {
                key: decision.metrics.get(key)
                for key in (
                    "eval_loss",
                    "cross_entropy",
                    "brier",
                    "hard_label_accuracy",
                    "expected_score_mae",
                    "decisions",
                    "distribution_decisions",
                    "mean_decisions",
                    "hard_label_decisions",
                )
            },
            "coverage": decision.coverage,
            "assessment": decision.facts.get("assessment"),
            "findings": decision.facts.get("findings", []),
            "error": decision.failure,
        }
        if decision
        else None,
        "latest_generation_check": {
            "id": str(generated.pk),
            "state": generated.state,
            "step": generated.step,
            "attempt": generated.attempt,
            "stream": generated.stream,
            "observed_at": _iso(generated.observed_at),
            "sample_fingerprint": generated.facts.get("generation_sample_fingerprint"),
            "generation": {
                key: generated.metrics["generation"].get(key)
                for key in (
                    "scored",
                    "expected",
                    "coverage",
                    "accuracy",
                    "pass_rate",
                    "macro_f1",
                    "technical_errors",
                    "unscorable",
                )
            },
            "findings": generated.facts.get("findings", []),
            "assessment": generated.facts.get("assessment"),
        }
        if generated
        else None,
        "latest_check": {
            "id": str(check.pk),
            "state": check.state,
            "step": check.step,
            "stream": check.stream,
            "observed_at": _iso(check.observed_at),
            "loss": check.metrics.get("eval_loss"),
            "coverage": check.coverage,
            "generation": {
                key: generation.get(key)
                for key in (
                    "scored",
                    "expected",
                    "coverage",
                    "accuracy",
                    "pass_rate",
                    "macro_f1",
                    "technical_errors",
                )
            },
            "error": check.failure,
            "findings": check.facts.get("findings", []),
        }
        if check
        else None,
        "selected_checkpoint": {
            "id": str(selected.pk),
            "step": selected.step,
            "state": selected.state,
            "verification": selected.verification,
        }
        if selected
        else None,
        "current": (job.progress or {}).get("monitoring") or {},
        "inspect_tool": "inspect_training_progress",
        "reads_invoke_provider": False,
    }


def examples(job, check_id, *, offset=0, limit=25):
    check = job.validation_runs.get(id=check_id)
    if not check.evidence:
        return {"items": [], "count": 0, "next_offset": None, "available": False}
    with check.evidence.open("rb") as source:
        rows = json.load(source)
    if fingerprint(rows) != check.evidence_sha256:
        raise ValueError("Retained evidence checksum mismatch")
    return {
        "items": rows[offset : offset + limit],
        "count": len(rows),
        "available": True,
        "next_offset": offset + limit if offset + limit < len(rows) else None,
        "sha256": check.evidence_sha256,
    }
