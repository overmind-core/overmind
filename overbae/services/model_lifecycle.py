"""What this environment's models and training runs still need on Modal, and the daily sweep.

``overbae/modal/lifecycle.py`` holds the ages and decides what goes; this module says what is
in use. A model leaves serving as ``archived``: its checkpoint stays in S3 and a retry deploys
it again.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, Max, OuterRef, Q
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from modal_shared.training_release import evaluation_identity, serving_identity
from overbae.jobs import enqueue
from overbae.modal import lifecycle
from overbae.modal.model_registry import get_hf_base
from overbae.models import (
    Capability,
    DedicatedDeployment,
    DeployedModel,
    FinetuningJob,
    NativeEvaluationPlan,
    TrainingCheckpoint,
    TrainingPreparation,
    TrainingValidationRun,
)
from overbae.services import finetuning_checkpoints, training_release
from overbae.services.deployment import ACTIVE_STATUSES

logger = logging.getLogger(__name__)

IDLE = timedelta(days=60)
RUN_GRACE = timedelta(days=7)
# A retained checkpoint of a run that ended without a model, and evidence nobody collected.
RETAINED = timedelta(days=30)
# A decision model's merged weights exist nowhere else, so a deleted one can come back for a while.
DELETED_DECISION_GRACE = timedelta(days=30)

Status = DeployedModel.Status


def _volume_path(path: str) -> str:
    return path.removeprefix("/weights/").strip("/")


def _base_folder(model: str) -> str:
    return get_hf_base(model).replace("/", "--")


def serving_paths(deployed: DeployedModel) -> set[str]:
    """The folders that exist for this model alone. A shared base is not one."""
    path = _volume_path(deployed.adapter_path or deployed.weights_path)
    if not path or path.startswith(".base_models/"):
        return set()
    if path.startswith(".decisions/"):
        return {path, path.replace(".decisions/", ".decision-serving/", 1)}
    return {path}


def _bases(deployed: DeployedModel) -> set[str]:
    path = _volume_path(deployed.weights_path)
    if path.startswith(".base_models/"):
        return {path.split("/")[1]}
    return set()


def _holds_files(now):
    """Models whose files stay: served, on their way there, or a decision model that is
    archived or just deleted, whose merged weights exist nowhere else. A failed one stays too:
    its files may be the only copy a retry has."""
    decision = Q(inference_contract="decision")
    return (
        Q(status__in=[Status.READY, Status.FAILED, Status.DELETING, *ACTIVE_STATUSES])
        | decision & Q(status=Status.ARCHIVED)
        | decision & Q(status=Status.DELETED, status_changed_at__gte=now - DELETED_DECISION_GRACE)
    )


def _models():
    """Models a person can call. A base deployed only for an evaluation fetches itself again."""
    return DeployedModel.objects.filter(
        Q(finetuning_job__isnull=False)
        | Exists(DedicatedDeployment.objects.filter(deployed_model=OuterRef("pk")))
        | Exists(Capability.objects.filter(active_model=OuterRef("pk")))
    )


def _run_ids(job: FinetuningJob) -> set[str]:
    submitted = (job.provider_submission or {}).get("run_id")
    return {run for run in (job.remote_job_id.split(":", 1)[0], submitted) if run}


def run_states(items: list[dict], now) -> dict[str, str]:
    """The state ``lifecycle.Keep.runs`` wants for each run on the Volume that has a job."""
    model_parts = {
        item["path"].split("/")[1]: {"final", "merged"} & item["parts"].keys()
        for item in items
        if item["kind"] == "run"
    }
    evidence = set(
        TrainingValidationRun.objects.filter(evidence="", created_at__gte=now - RETAINED)
        .exclude(evidence_sha256="")
        .values_list("job_id", flat=True)
    )
    retained = set(
        TrainingCheckpoint.objects.filter(state="available").values_list("job_id", flat=True)
    )
    paths = {item["path"] for item in items if item["volume"] == "weights"}
    deployments = {
        deployed.finetuning_job_id: deployed
        for deployed in DeployedModel.objects.filter(
            status__in=[Status.READY, Status.ARCHIVED], finetuning_job__isnull=False
        )
    }

    def landed(job, parts):
        """The archive does not hold a decision model's merged weights, so a run that has
        them keeps them until both serving folders exist."""
        deployed = deployments.get(job.pk)
        if not deployed or not parts:
            return False
        merged = deployed.inference_contract == "decision" and "merged" in parts
        if merged and not serving_paths(deployed) <= paths:
            return False
        return finetuning_checkpoints.checkpoint_archive_exists(job)

    states = {}
    for job in FinetuningJob.objects.filter(provider=FinetuningJob.Provider.MODAL):
        found = _run_ids(job) & model_parts.keys()
        if not found:
            continue
        settled = job.completed_at or job.updated_at
        succeeded = job.status == FinetuningJob.Status.SUCCEEDED
        held = job.pk in evidence or (not succeeded and job.pk in retained)
        if not job.is_terminal or now - settled < (RETAINED if held else RUN_GRACE):
            state = "live"
        elif not succeeded:
            state = "failed"
        elif landed(job, set().union(*(model_parts[run] for run in found))):
            state = "landed"
        else:
            state = "finished"
        states.update(dict.fromkeys(found, state))
    return states


def _pinned_releases() -> set[str]:
    root = Path(__file__).resolve().parents[2]
    pinned = {
        training_release.current()["app"],
        evaluation_identity(root)["app"],
        serving_identity(root)["app"],
    }
    for runtime in DeployedModel.objects.filter(
        inference_contract="decision", status__in=[Status.READY, *ACTIVE_STATUSES]
    ).values_list("serving_runtime", flat=True):
        pinned.add((runtime or {}).get("app", ""))
    for configuration in FinetuningJob.objects.exclude(
        status__in=["succeeded", "failed", "cancelled"]
    ).values_list("requested_configuration", flat=True):
        pinned.add(((configuration or {}).get("runtime") or {}).get("app", ""))
    for configuration in (
        NativeEvaluationPlan.objects.filter(deleted_at=None)
        .exclude(state="completed")
        .values_list("config", flat=True)
    ):
        pinned.add(((configuration or {}).get("runtime") or {}).get("app", ""))
    return pinned - {""}


def in_use(items: list[dict], now, *, leaving=()) -> lifecycle.Keep:
    """``leaving``: ready models about to be archived, counted as gone."""
    leaving = {deployed.pk for deployed in leaving}
    bases, serving, released = set(), set(), set()
    held = set(_models().filter(_holds_files(now)).values_list("pk", flat=True)) - leaving
    for deployed in _models():
        if deployed.pk in held:
            bases |= _bases(deployed)
            serving |= serving_paths(deployed)
        elif deployed.pk in leaving or deployed.status in (Status.ARCHIVED, Status.DELETED):
            released |= serving_paths(deployed)
    # A decision model names the exact copy of its base, file dates included.
    bases |= {
        _base_folder(model)
        for model in DeployedModel.objects.filter(inference_contract="decision").values_list(
            "base_model_id", flat=True
        )
        if model
    }
    open_jobs = FinetuningJob.objects.exclude(status__in=["succeeded", "failed", "cancelled"])
    bases |= {_base_folder(model) for model in open_jobs.values_list("base_model", flat=True)}
    preparations = set(open_jobs.exclude(preparation=None).values_list("preparation_id", flat=True))
    preparations |= set(
        TrainingPreparation.objects.filter(state__in=["queued", "starting", "running"]).values_list(
            "pk", flat=True
        )
    )
    return lifecycle.Keep(
        bases=frozenset(bases),
        serving=frozenset(serving),
        released=frozenset(released - serving),
        runs=run_states(items, now),
        preparations=frozenset(str(pk) for pk in preparations),
        releases=frozenset(_pinned_releases()),
    )


def _idle(now):
    """Chat models nobody called in ``IDLE``. A decision model is never idle: its merged
    weights are not in the archive."""
    return (
        DeployedModel.objects.filter(
            status=Status.READY,
            inference_contract="chat",
            finetuning_job__isnull=False,
            project__keep_models_ready=False,
        )
        .exclude(Exists(Capability.objects.filter(active_model=OuterRef("pk"))))
        .exclude(
            Exists(
                DedicatedDeployment.objects.filter(
                    deployed_model=OuterRef("pk"), status__in=DedicatedDeployment.LIVE
                )
            )
        )
        .annotate(
            last_used=Greatest(
                Coalesce(Max("inference_calls__created_at"), "created_at"),
                Coalesce("status_changed_at", "created_at"),
            )
        )
        .filter(last_used__lt=now - IDLE)
        .select_related("finetuning_job")
    )


def idle_models(now) -> list[DeployedModel]:
    """Idle models S3 can bring back."""
    return [
        row
        for row in _idle(now)
        if finetuning_checkpoints.checkpoint_archive_exists(row.finetuning_job)
    ]


def missing_models(items: list[dict], now) -> list[DeployedModel]:
    """Ready models whose own files, or whose base, the Volume does not hold. One that became
    ready while the Volume was being listed is not missing."""
    paths = {item["path"] for item in items if item["volume"] == "weights"}
    return [
        deployed
        for deployed in DeployedModel.objects.filter(
            Q(status_changed_at=None) | Q(status_changed_at__lt=now - timedelta(hours=1)),
            status=Status.READY,
            finetuning_job__isnull=False,
        ).select_related("finetuning_job")
        if deployed.weights_path
        and not (
            {_volume_path(deployed.adapter_path or deployed.weights_path)}
            | {f".base_models/{base}" for base in _bases(deployed)}
        )
        <= paths
    ]


def _archive(models: list[DeployedModel]) -> int:
    """Rows still ready become ``archived``. One S3 cannot bring back becomes ``failed``, which
    keeps what files it has."""
    count = 0
    now = timezone.now()
    for deployed in models:
        restorable = finetuning_checkpoints.archive_state(deployed.finetuning_job)
        if restorable is None:
            continue
        # The generation: a redeploy since the listing made this another deployment.
        count += DeployedModel.objects.filter(
            pk=deployed.pk,
            status=Status.READY,
            deployment_generation=deployed.deployment_generation,
        ).update(
            status=Status.ARCHIVED if restorable else Status.FAILED,
            status_changed_at=now,
            deployment_stage="",
            inference_url="",
            error_message=""
            if restorable
            else "Serving files are missing on Modal and S3 holds no checkpoint.",
        )
    return count


def _expire(removals: list[dict]) -> list[dict]:
    """Records stop offering files before the files go. A preparation a new job took since the
    plan stays."""
    preparations = {
        item["path"].split("/")[-1] for item in removals if item["kind"] == "preparation"
    }
    taken = set()
    for pk in TrainingPreparation.objects.filter(pk__in=preparations).values_list("pk", flat=True):
        with transaction.atomic():
            row = TrainingPreparation.objects.select_for_update().get(pk=pk)
            open_jobs = row.training_jobs.exclude(status__in=["succeeded", "failed", "cancelled"])
            if open_jobs.exists():
                taken.add(str(pk))
            elif row.state == "ready":
                TrainingPreparation.objects.filter(pk=pk).update(state="expired")
    runs = set()
    for item in removals:
        if item["kind"] == "run":
            _, run, *part = item["path"].split("/")
            if not part or part[0].startswith("monitoring-checkpoint"):
                runs.add(run)
    jobs = [
        job.pk
        for job in FinetuningJob.objects.filter(retained_checkpoints__state="available").distinct()
        if _run_ids(job) & runs
    ]
    TrainingCheckpoint.objects.filter(job__in=jobs, state="available").update(state="expired")
    return [
        item
        for item in removals
        if item["kind"] != "preparation" or item["path"].split("/")[-1] not in taken
    ]


def _over_limit(removals: list[dict], limit_gib: float) -> bool:
    size = lifecycle.total_gib(removals)
    if size <= limit_gib:
        return False
    logger.error(
        "Modal lifecycle sweep stopped: %.0f GiB is over the limit of %.0f. Check it with "
        "manage.py model_lifecycle",
        size,
        limit_gib,
    )
    return True


def sweep(*, apply: bool = True, limit_gib: float = lifecycle.LIMIT_GIB) -> dict:
    """Bring model states in line with the files, then remove what nothing needs."""
    if settings.DEBUG and apply:
        # A development stack shares its Modal environment, whose own daily sweep goes by age.
        return {"skipped": "development"}
    environment = training_release.current()["environment"]
    now = timezone.now()
    items = lifecycle.inventory(environment)
    if not any(item["kind"] == "base" for item in items) and _models().exists():
        raise RuntimeError("Modal listed no base model; nothing was archived or removed.")
    missing, idle = missing_models(items, now), idle_models(now)
    idle = [deployed for deployed in idle if deployed.pk not in {row.pk for row in missing}]
    ages = {
        "now": now.timestamp(),
        "serving_since": lifecycle.serving_deployed_at(environment),
    }
    keep = in_use(items, now, leaving=[*missing, *idle])
    removals = lifecycle.plan(items, keep, **ages)
    releases = lifecycle.stale_releases(lifecycle.list_apps(environment), keep, now=now.timestamp())
    result = {
        "gib": round(lifecycle.total_gib(removals), 1),
        "remove": lifecycle.summary(removals),
        "archive_missing": len(missing),
        "archive_idle": len(idle),
        "stop_apps": len(releases),
    }
    if not apply:
        return result
    _archive(missing)
    if _over_limit(removals, limit_gib):
        return {**result, "stopped": "limit"}
    # Asked again: a model called or made active since the listing is no longer idle.
    planned = {deployed.pk for deployed in idle}
    _archive([deployed for deployed in _idle(now) if deployed.pk in planned])
    removals = lifecycle.plan(items, in_use(items, now), **ages)
    if _over_limit(removals, limit_gib):
        return {**result, "stopped": "limit"}
    removals = _expire(removals)
    if removals:
        done = lifecycle.remove(removals, environment)
        result.update(freed_gib=round(done["bytes"] / lifecycle.GIB, 1), kept=done["kept"])
    for app in releases:
        lifecycle.stop_release(app, environment)
    logger.info("Modal lifecycle sweep: %s", result)
    return result


def forget(job: FinetuningJob) -> None:
    """Delete what a training job keeps on Modal and in S3. Call it in the transaction that
    deletes the job, before the row goes."""
    from overbae.tasks.model_lifecycle import forget_training  # The task runs this service.

    if job.provider != FinetuningJob.Provider.MODAL:
        return
    deployed = DeployedModel.objects.filter(finetuning_job=job).first()
    folders = {"training": {f"runs/{run}" for run in _run_ids(job)}, "weights": set()}
    if deployed:
        folders["weights"] = serving_paths(deployed)
    removals = [
        {"volume": volume, "path": path}
        for volume, paths in folders.items()
        for path in sorted(paths)
    ]
    # Twice: an archive that was still being written when the job went lands within the hour.
    for delay in (0, 3600):
        enqueue(forget_training, str(job.pk), str(job.triggered_by_id or ""), removals, delay=delay)


def forget_files(job_id: str, user_id: str, removals: list[dict]) -> None:
    try:
        finetuning_checkpoints.delete_archive(user_id, job_id)
    finally:
        if removals:
            lifecycle.remove(removals, training_release.current()["environment"])
