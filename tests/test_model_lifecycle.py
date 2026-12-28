"""What the daily Modal sweep may take, what it must leave, and how an archived model returns."""

import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from conftest import TRAIN_ROWS, frozen_dataset
from django.utils import timezone
from factories import make_project, make_user
from job_queue import queued, run_jobs
from rest_framework.test import APIClient

from overbae.modal import lifecycle, modal_lifecycle_worker
from overbae.modal.model_registry import get_hf_base
from overbae.models import (
    Capability,
    DeployedModel,
    FinetuningJob,
    InferenceCall,
    Project,
    TrainingCheckpoint,
    TrainingPreparation,
)
from overbae.services import decision_serving, deployment, model_lifecycle
from overbae.services.finetuning_checkpoints import CheckpointArchiveError
from overbae.tasks.model_lifecycle import forget_training

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("model-lifecycle")]

BASE = "unsloth--Qwen3-1.7B"
OLD = 90


class Archive:
    """The checkpoint bucket: the keys it holds. The argument names are boto3's."""

    def __init__(self):
        self.keys = set()
        self.down = self.locked = False

    def head_object(self, *, Bucket, Key):  # noqa: N803
        if self.down:
            raise EndpointConnectionError(endpoint_url="https://s3.example")
        if Key not in self.keys:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": 2_000_000}

    def list_objects_v2(self, *, Bucket, Prefix):  # noqa: N803
        return {"Contents": [{"Key": key} for key in self.keys if key.startswith(Prefix)]}

    def delete_objects(self, *, Bucket, Delete):  # noqa: N803
        if self.locked:
            return {"Errors": [{"Key": "x", "Code": "AccessDenied"}]}
        self.keys -= {item["Key"] for item in Delete["Objects"]}
        return {}


@pytest.fixture
def archive(monkeypatch, settings):
    settings.AWS_BUCKET_NAME = "checkpoints"
    bucket = Archive()
    monkeypatch.setattr("boto3.client", lambda *args, **kwargs: bucket)
    return bucket


@pytest.fixture
def cloud(lifecycle_backend, monkeypatch):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "qualification")
    return lifecycle_backend


@pytest.fixture
def project():
    return make_project(member=make_user())


def ago(days):
    return timezone.now() - timedelta(days=days)


def item(kind, path, *, days=OLD, gib=1.0, volume="weights", **extra):
    return {
        "volume": volume,
        "kind": kind,
        "path": path,
        "bytes": int(gib * lifecycle.GIB),
        "used_at": ago(days).timestamp(),
        **extra,
    }


def base(name=BASE, **fields):
    return item("base", f".base_models/{name}", repo=name.replace("--", "/", 1), draft="", **fields)


def train(project, archive=None, *, status="succeeded", days=OLD, **fields):
    dataset = frozen_dataset(project, TRAIN_ROWS, name=uuid.uuid4().hex, contract="train")
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        triggered_by=project.owner,
        provider="modal",
        base_model="Qwen/Qwen3-1.7B",
        status=status,
        remote_job_id=f"ft-{uuid.uuid4().hex[:8]}:fc-1",
        **fields,
    )
    FinetuningJob.objects.filter(pk=job.pk).update(completed_at=ago(days), updated_at=ago(days))
    if archive is not None:
        archive.keys.add(f"{project.owner_id}/{job.pk}/checkpoints/checkpoint.zip")
    return job


def deploy(job, *, status="ready", days=OLD, **fields):
    name = f"ft-{str(job.pk)[:8]}"
    values = {
        "weights_path": f"/weights/.base_models/{BASE}",
        "adapter_path": f"/weights/.adapters/{name}",
        **fields,
    }
    model = DeployedModel.objects.create(
        project=job.project,
        finetuning_job=job,
        model_id=name,
        base_model_id=job.base_model,
        status=status,
        **values,
    )
    DeployedModel.objects.filter(pk=model.pk).update(created_at=ago(days))
    model.refresh_from_db()
    return model


def adapter(model, **fields):
    return item("serving", model.adapter_path.removeprefix("/weights/"), gib=0.1, **fields)


def run_item(job, *parts, **fields):
    return item(
        "run",
        f"runs/{job.remote_job_id.split(':')[0]}",
        volume="training",
        parts=dict.fromkeys(parts, lifecycle.GIB),
        **fields,
    )


def status(model):
    return DeployedModel.objects.get(pk=model.pk).status


def test_an_idle_model_is_archived_and_its_copy_leaves_with_an_unused_base(cloud, archive, project):
    model = deploy(train(project, archive))
    cloud.items = [base(), adapter(model)]
    model_lifecycle.sweep()
    assert status(model) == "archived"
    assert set(cloud.removed) == {f".base_models/{BASE}", f".adapters/{model.model_id}"}


@pytest.mark.parametrize(
    "reason", ["called", "kept project", "active", "no archive", "new", "decision"]
)
def test_a_model_somebody_needs_stays_ready_with_its_files(cloud, archive, project, reason):
    job = train(project, None if reason == "no archive" else archive)
    model = deploy(job, days=5 if reason == "new" else OLD)
    if reason == "called":
        call = InferenceCall.objects.create(deployed_model=model, project=project)
        InferenceCall.objects.filter(pk=call.pk).update(created_at=ago(59))
    elif reason == "kept project":
        Project.objects.filter(pk=project.pk).update(keep_models_ready=True)
    elif reason == "active":
        Capability.objects.create(project=project, name="a", slug="a", active_model=model)
    elif reason == "decision":
        DeployedModel.objects.filter(pk=model.pk).update(inference_contract="decision")
    cloud.items = [base(), adapter(model)]
    model_lifecycle.sweep()
    assert (status(model), cloud.removed) == ("ready", [])


def test_a_ready_model_without_its_base_becomes_archived_or_failed_with_its_last_copy(
    cloud, archive, project
):
    restorable, last_copy = deploy(train(project, archive), days=1), deploy(train(project), days=1)
    just_ready = deploy(train(project, archive), days=1)
    DeployedModel.objects.filter(pk=just_ready.pk).update(status_changed_at=timezone.now())
    cloud.items = [base("org--other", days=1), adapter(restorable), adapter(last_copy)]
    archive.down = True
    model_lifecycle.sweep()
    assert (status(restorable), status(last_copy)) == ("ready", "ready")
    archive.down = False
    model_lifecycle.sweep()
    assert (status(restorable), status(last_copy)) == ("archived", "failed")
    assert status(just_ready) == "ready"
    model_lifecycle.sweep()
    assert cloud.removed == [f".adapters/{restorable.model_id}"]


def test_an_empty_listing_archives_and_removes_nothing(cloud, archive, project):
    model = deploy(train(project, archive))
    with pytest.raises(RuntimeError, match="listed no base"):
        model_lifecycle.sweep()
    assert status(model) == "ready"


@pytest.mark.parametrize("state", ["deleted", "archived"])
def test_a_decision_model_keeps_its_merged_weights_and_the_exact_base(
    cloud, archive, project, state
):
    model = deploy(
        train(project, archive),
        status=state,
        inference_contract="decision",
        weights_path="/weights/.decisions/" + "a" * 64,
        adapter_path="",
    )
    DeployedModel.objects.filter(pk=model.pk).update(status_changed_at=ago(3))
    folders = [
        item("serving", f"{group}/{'a' * 64}", base=BASE)
        for group in (".decisions", ".decision-serving")
    ]
    cloud.items = [base(), *folders]
    model_lifecycle.sweep()
    assert cloud.removed == []


def test_an_open_job_keeps_its_base_and_its_prepared_data(cloud, archive, project):
    job = train(project, status="awaiting_launch")
    kept, spent = (
        TrainingPreparation.objects.create(
            cell=job.dataset.cells.first(), signature=name * 64, state="ready", deadline=ago(80)
        )
        for name in "ab"
    )
    FinetuningJob.objects.filter(pk=job.pk).update(preparation=kept, completed_at=None)
    cloud.items = [base(get_hf_base(job.base_model).replace("/", "--"))] + [
        item("preparation", f"preparations/{prep.pk}", volume="training") for prep in (kept, spent)
    ]
    model_lifecycle.sweep()
    assert cloud.removed == [f"preparations/{spent.pk}"]
    kept.refresh_from_db()
    spent.refresh_from_db()
    assert (kept.state, spent.state) == ("ready", "expired")


def test_a_finished_run_loses_its_working_files_and_its_model_only_once_archived(
    cloud, archive, project
):
    parts = ("data.jsonl", "recovery", "monitoring-checkpoint-1-20", "final", "train_stdout.log")
    landed, unarchived, undeployed, fresh = (
        train(project, archive),
        train(project),
        train(project, archive),
        train(project, archive, days=2),
    )
    for job in (landed, unarchived):
        deploy(job, days=1)
    TrainingCheckpoint.objects.create(
        job=landed, key="1:20", attempt=1, step=20, state="available", identity="a" * 64
    )
    jobs = [landed, unarchived, undeployed, fresh]
    cloud.items = [base()] + [run_item(job, *parts) for job in jobs]
    cloud.items += [adapter(job.deployed_model) for job in (landed, unarchived)]
    model_lifecycle.sweep()

    def left(job):
        folder = f"runs/{job.remote_job_id.split(':')[0]}/"
        return {part for part in parts if folder + part not in cloud.removed}

    assert left(landed) == {"train_stdout.log"}
    assert left(unarchived) == left(undeployed) == {"final", "train_stdout.log"}
    assert left(fresh) == set(parts)
    assert landed.retained_checkpoints.get().state == "expired"


@pytest.mark.parametrize(
    ("case", "goes"),
    [
        ("failed", True),
        ("cancelled", True),
        ("failed yesterday", False),
        ("running", False),
        ("submission unknown", False),
        ("cancelled with a recent checkpoint", False),
        ("no job, 30 days", True),
        ("no job, 3 days", False),
    ],
)
def test_a_run_goes_whole_only_when_nothing_can_come_of_it(cloud, project, case, goes):
    if case.startswith("no job"):
        cloud.items = [
            item("run", "runs/probe", volume="training", parts={}, days=int(case.split()[2]))
        ]
    else:
        days = 1 if "yesterday" in case else 20 if "checkpoint" in case else OLD
        job = train(
            project,
            status="submission_unknown" if "unknown" in case else case.split()[0],
            days=days,
        )
        if "checkpoint" in case:
            TrainingCheckpoint.objects.create(
                job=job, key="1:2", attempt=1, step=2, state="available", identity="a" * 64
            )
        cloud.items = [run_item(job, "data.jsonl")]
        if "unknown" in case:
            run = job.remote_job_id.split(":")[0]
            FinetuningJob.objects.filter(pk=job.pk).update(
                remote_job_id="", provider_submission={"state": "unknown", "run_id": run}
            )
    paths = [entry["path"] for entry in cloud.items]
    model_lifecycle.sweep()
    assert cloud.removed == (paths if goes else [])


def test_a_base_that_serves_a_capability_keeps_its_files(cloud, project):
    served, spent = (
        DeployedModel.objects.create(
            project=project,
            model_id=name,
            base_model_id="Qwen/Qwen3-1.7B",
            status="ready",
            weights_path=f"/weights/{name}",
        )
        for name in ("base--served", "base--spent")
    )
    Capability.objects.create(project=project, name="a", slug="a", active_model=served)
    cloud.items = [base(days=1)] + [item("serving", m.model_id) for m in (served, spent)]
    model_lifecycle.sweep()
    assert cloud.removed == ["base--spent"]


def test_a_decision_run_keeps_its_merged_weights_until_the_serving_copy_exists(
    cloud, archive, project
):
    job = train(project, archive)
    name = "a" * 64
    deploy(
        job,
        inference_contract="decision",
        weights_path=f"/weights/.decisions/{name}",
        adapter_path="",
    )
    run = run_item(job, "final", "merged")
    cloud.items = [base(), item("serving", f".decisions/{name}", base=BASE), run]
    model_lifecycle.sweep()
    assert cloud.removed == []
    cloud.items.append(item("serving", f".decision-serving/{name}"))
    model_lifecycle.sweep()
    assert set(cloud.removed) == {f"{run['path']}/final", f"{run['path']}/merged"}


def test_a_decision_run_without_merged_weights_needs_only_its_checkpoint_copy(
    cloud, archive, project
):
    job = train(project, archive)
    name = "b" * 64
    deploy(
        job,
        inference_contract="decision",
        weights_path=f"/weights/.decisions/{name}",
        adapter_path="",
    )
    run = run_item(job, "final")
    cloud.items = [base(), item("serving", f".decisions/{name}", base=BASE), run]
    model_lifecycle.sweep()
    assert cloud.removed == [f"{run['path']}/final"]


def test_the_cache_waits_for_a_deploy_that_no_longer_reads_it(cloud):
    cloud.items = [item("cache", "live", days=20, volume="cache")]
    cloud.deployed_at(datetime.now(UTC) - timedelta(days=40))
    model_lifecycle.sweep()
    assert cloud.removed == []
    cloud.deployed_at(datetime.now(UTC) - timedelta(days=1))
    model_lifecycle.sweep()
    assert cloud.removed == ["live"]


def test_old_releases_stop_unless_a_model_or_a_job_names_them(cloud, project):
    def app(family, digit):
        return f"overmind-{family}-{digit * 24}"

    ages = {"1": 1, "2": 2, "3": 3, "4": 30, "5": 40, "6": 50}
    cloud.apps(
        [(app("sft", digit), ago(days)) for digit, days in ages.items()]
        + [(app("decision-serve", digit), ago(days)) for digit, days in ages.items()]
        + [("overmind-inference", ago(300))]
    )
    deploy(
        train(project),
        inference_contract="decision",
        serving_runtime={"app": app("decision-serve", "5")},
    )
    train(project, status="running", requested_configuration={"runtime": {"app": app("sft", "6")}})
    cloud.items = [base()]
    model_lifecycle.sweep()
    assert sorted(cloud.stopped()) == sorted(
        f"ap-{name}"
        for name in (
            app("sft", "4"),
            app("sft", "5"),
            app("decision-serve", "4"),
            app("decision-serve", "6"),
        )
    )


def test_a_sweep_over_the_limit_removes_and_archives_nothing(cloud, archive, project, caplog):
    model = deploy(train(project, archive))
    cloud.items = [base(gib=600), adapter(model)]
    assert model_lifecycle.sweep()["stopped"] == "limit"
    assert (status(model), cloud.removed) == ("ready", [])
    assert "over the limit" in caplog.text
    model_lifecycle.sweep(limit_gib=700)
    assert (status(model), len(cloud.removed)) == ("archived", 2)


def test_a_call_to_an_archived_model_says_so_and_a_retry_deploys_it(archive, project, serving):
    model = deploy(train(project, archive), status="archived")
    client = APIClient()
    client.force_authenticate(project.owner)
    body = {"model": model.model_id, "messages": [{"role": "user", "content": "hi"}]}
    answer = client.post("/api/v1/chat/completions", body, format="json")
    assert (answer.status_code, answer.data["error"]["code"]) == (410, "model_archived")
    assert "Redeploy" in answer.data["error"]["message"]
    assert client.post(f"/api/deployed-models/{model.pk}/retry/").status_code == 200
    assert status(model) == "queued"


def test_a_redeployed_decision_model_restores_its_checkpoint_on_the_current_release(
    archive, project, monkeypatch, fake_modal
):
    monkeypatch.setenv("MODAL_ENVIRONMENT", "qualification")
    restored = []
    fake_modal.deploy(
        "overmind-register", "restore_training_checkpoint", lambda **call: restored.append(call)
    )
    model = deploy(
        train(project, archive),
        status="archived",
        inference_contract="decision",
        serving_runtime={"app": "overmind-decision-serve-old", "environment": "qualification"},
    )
    deployment.retry_deployment(model.pk)
    deployment.advance_deployment(model.pk)
    model.refresh_from_db()
    assert model.serving_runtime["app"] == decision_serving.current_runtime()["app"]
    assert restored[0]["job_id"] == str(model.finetuning_job_id)


def test_deleting_a_job_deletes_its_files_and_its_archive(cloud, archive, project, monkeypatch):
    model = deploy(train(project, archive), adapter_path="", weights_path="/weights/ft-merged")
    run = model.finetuning_job.remote_job_id.split(":")[0]
    other = train(project, archive)
    client = APIClient()
    client.force_authenticate(project.owner)
    assert client.delete(f"/api/finetuning-jobs/{model.finetuning_job_id}/").status_code == 204
    run_jobs(forget_training)
    assert set(cloud.removed) == {f"runs/{run}", "ft-merged"}
    late = f"{project.owner_id}/{model.finetuning_job_id}/metrics.json"
    assert archive.keys == {f"{project.owner_id}/{other.pk}/checkpoints/checkpoint.zip"}
    archive.keys.add(late)
    [again] = queued(forget_training)
    archive.locked = True
    cloud.removed.clear()
    with pytest.raises(CheckpointArchiveError):
        forget_training(**again)
    assert "ft-merged" in cloud.removed
    archive.locked = False
    forget_training(**again)
    assert late not in archive.keys


@pytest.fixture
def volumes(tmp_path):
    roots = {name: tmp_path / name for name in ("weights", "training", "cache")}

    def write(volume, path, text="x", days=OLD):
        target = roots[volume] / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        stamp = time.time() - days * lifecycle.DAY
        os.utime(target, (stamp, stamp))

    for root in roots.values():
        root.mkdir()
    write("weights", ".base_models/org--a/model.safetensors")
    write("weights", ".base_models/org--a/.base-manifest.json", json.dumps({"repo": "org/a"}))
    write("weights", ".base_models/org--b/.base-manifest.json", json.dumps({"repo": "org/b"}))
    write("weights", ".base_models/org--b/.base-used", days=1)
    write("weights", ".adapters/ft-1/adapter_model.safetensors")
    write("weights", ".adapters/ft-2/.meta.json", '{"base_path": ".base_models/org--a"}', days=3)
    write("weights", "merged-1/model.safetensors")
    write("weights", ".staging/crashed/model.safetensors", days=2)
    write("weights", ".staging/deploying/model.safetensors", days=0)
    write("training", "runs/ft-1/recovery/checkpoint-1/state.pt")
    write("cache", "contract/part-0.safetensors")
    write("cache", "contract/current.json", days=2)
    return roots, write


def test_the_worker_dates_a_base_and_a_cache_entry_by_use(volumes):
    roots, _ = volumes
    items = {entry["path"]: entry for entry in modal_lifecycle_worker.survey(roots)}
    assert set(items) == {
        ".base_models/org--a",
        ".base_models/org--b",
        ".adapters/ft-1",
        ".adapters/ft-2",
        ".staging/crashed",
        ".staging/deploying",
        "merged-1",
        "runs/ft-1",
        "contract",
    }
    days = {
        path: round((time.time() - entry["used_at"]) / lifecycle.DAY)
        for path, entry in items.items()
    }
    assert (days[".base_models/org--a"], days[".base_models/org--b"], days["contract"]) == (
        OLD,
        1,
        2,
    )
    removals = lifecycle.plan(
        items.values(), lifecycle.Keep(), now=time.time(), serving_since=time.time()
    )
    assert {entry["path"] for entry in removals} == {
        ".adapters/ft-1",
        ".staging/crashed",
        "merged-1",
        "runs/ft-1",
    }


def test_the_worker_keeps_what_was_used_since_the_plan_or_left_hugging_face(volumes):
    roots, write = volumes
    removals = [entry for entry in modal_lifecycle_worker.survey(roots) if entry["kind"] == "base"]
    write("weights", ".base_models/org--b/.base-used", days=0)
    result = modal_lifecycle_worker.discard(removals, roots, on_hub=lambda repo: False)
    assert result["removed"] == []
    assert {entry["reason"] for entry in result["kept"]} == {
        "used since the plan",
        "not on Hugging Face",
    }
    result = modal_lifecycle_worker.discard(removals, roots, on_hub=lambda repo: True)
    assert result["removed"] == [".base_models/org--a"]
    assert not (roots["weights"] / ".base_models/org--a").exists()


@pytest.mark.parametrize("path", ["", ".", "runs", ".adapters", "../weights", "/weights/merged-1"])
def test_the_worker_refuses_a_path_that_is_not_one_item(volumes, path):
    roots, _ = volumes
    with pytest.raises(ValueError, match="Refusing"):
        modal_lifecycle_worker.discard([{"volume": "training", "path": path}], roots)
