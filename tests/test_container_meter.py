import time
from decimal import Decimal

import pytest
from conftest import TRAIN_ROWS, frozen_dataset
from factories import make_project, make_user

from modal_shared.container_meter import STORE
from overbae.models import BillingTelemetry, DeployedModel, FinetuningJob, MeteredContainer
from overbae.services import container_meter

pytestmark = [pytest.mark.django_db, pytest.mark.covers("ledger")]

# FakeModal's rates: H100 3.95/h, CPU 0.0473 per core-hour, memory 0.008 per GiB-hour.
H100, CPU, MEMORY = Decimal("3.95") / 3600, Decimal("0.0473") / 3600, Decimal("0.008") / 3600


def report(container, wall, refs, *, gpu_count=1, stopped=False, last_ref=None, default_ref=None):
    started = time.time() - wall
    return {
        "container": container,
        "function": "H100_vllm_lora",
        "gpu": "H100",
        "gpu_count": gpu_count,
        "cpu": 8,
        "memory_gib": 64,
        "started_at": started,
        "seen_at": started + wall,
        "wall_seconds": wall,
        "cpu_core_seconds": 8 * wall,
        "memory_gib_seconds": 64 * wall,
        "usage_measured": True,
        "refs": refs,
        "last_ref": last_ref,
        "default_ref": default_ref,
        "stopped": stopped,
    }


def cost(wall, gpu_count=1):
    return Decimal(wall) * (gpu_count * H100 + 8 * CPU + 64 * MEMORY)


def reports(fake_modal):
    return fake_modal.dictionaries.setdefault(("", STORE), {})


def spent(project):
    rows = BillingTelemetry.objects.filter(project=project)
    return -sum((row.amount for row in rows), Decimal(0))


def test_a_shared_container_divides_its_time_by_requests_and_idle_goes_to_the_last(fake_modal):
    a, b = make_project(member=make_user()), make_project(member=make_user())
    DeployedModel.objects.create(project=a, model_id="ft-a")
    DeployedModel.objects.create(project=b, model_id="ft-b")
    # B served more, A last: the idle minute after is A's.
    refs, last = {"served_model:ft-a": 30, "served_model:ft-b": 90}, "served_model:ft-a"
    reports(fake_modal)["ta-1"] = report("ta-1", 60, refs, last_ref=last)
    container_meter.collect()
    reports(fake_modal)["ta-1"] = report("ta-1", 120, refs, last_ref=last)
    container_meter.collect()

    assert spent(a) == pytest.approx(cost(60) / 4 + cost(60), abs=Decimal("1e-6"))
    assert spent(b) == pytest.approx(cost(60) * 3 / 4, abs=Decimal("1e-6"))
    row = BillingTelemetry.objects.get(project=a)
    assert (row.user_id, row.cause_kind, row.unit, row.quantity) == (
        a.owner_id,
        "deployed_model",
        "second",
        Decimal(75),
    )
    assert row.provider_ref == "ta-1" and row.resource.startswith("modal H100 x1")


def test_a_cancelled_training_container_is_charged_to_the_owner_for_what_ran(fake_modal):
    owner, starter = make_user(), make_user()
    project = make_project(member=owner)
    job = FinetuningJob.objects.create(
        project=project,
        dataset=frozen_dataset(project, TRAIN_ROWS, name="chat", contract="train"),
        base_model="Qwen/Qwen3-8B",
        status=FinetuningJob.Status.CANCELLED,
        triggered_by=starter,
    )
    ref = f"finetune_job:{job.pk}"
    reports(fake_modal)["tr-1"] = report("tr-1", 300, {ref: 290}, gpu_count=2, stopped=True)
    container_meter.collect()

    (row,) = BillingTelemetry.objects.filter(project=project)
    assert (row.user_id, row.actor_id, row.cause_id) == (owner.pk, starter.pk, str(job.pk))
    assert -row.amount == pytest.approx(cost(300, gpu_count=2), abs=Decimal("1e-6"))
    job.refresh_from_db()
    assert job.cost_usd == pytest.approx(-row.amount, abs=Decimal("1e-4"))
    assert MeteredContainer.objects.get(pk="tr-1").finished
    assert "tr-1" not in reports(fake_modal)


def test_container_time_no_record_explains_is_named_and_charged_to_no_one(fake_modal, caplog):
    reports(fake_modal)["tu-1"] = report("tu-1", 60, {"served_model:gone": 60}, stopped=True)
    container_meter.collect()
    assert not BillingTelemetry.objects.exists()
    assert "unknown billing ref is absorbed" in caplog.text
    assert "tu-1" not in reports(fake_modal)


def test_a_shared_preparation_is_charged_to_the_first_job_that_used_it(fake_modal):
    from datetime import timedelta

    from django.utils import timezone

    from overbae.models import TrainingPreparation

    owner = make_user()
    project = make_project(member=owner)
    cell = frozen_dataset(project, TRAIN_ROWS, name="chat", contract="train").active_cell
    preparation = TrainingPreparation.objects.create(
        cell=cell, signature="s" * 64, deadline=timezone.now() + timedelta(hours=1)
    )
    ref = f"training_preparation:{preparation.pk}"
    reports(fake_modal)["tp-1"] = report("tp-1", 60, {ref: 60})
    container_meter.collect()
    (alone,) = BillingTelemetry.objects.filter(project=project)
    assert (alone.cause_kind, alone.user_id) == ("training_preparation", owner.pk)

    job = FinetuningJob.objects.create(
        project=project, dataset=cell.dataset, base_model="Qwen/Qwen3-8B", preparation=preparation
    )
    reports(fake_modal)["tp-1"] = report("tp-1", 120, {ref: 120})
    container_meter.collect()
    used = BillingTelemetry.objects.get(project=project, cause_kind="finetune_job")
    assert used.cause_id == str(job.pk)


def test_a_container_that_reports_again_after_a_gap_is_charged_for_the_gap(fake_modal):
    project = make_project(member=make_user())
    DeployedModel.objects.create(project=project, model_id="ft-gap")
    ref = "served_model:ft-gap"
    silent = report("tg-1", 60, {ref: 60}, last_ref=ref)
    silent["seen_at"] -= 600
    reports(fake_modal)["tg-1"] = silent
    container_meter.collect()
    assert "tg-1" not in reports(fake_modal)

    reports(fake_modal)["tg-1"] = report("tg-1", 720, {ref: 60}, last_ref=ref)
    container_meter.collect()
    assert spent(project) == pytest.approx(cost(720), abs=Decimal("1e-6"))
