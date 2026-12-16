import shutil
from itertools import product
from types import SimpleNamespace

import pytest
from conftest import TRAIN_ROWS, frozen_dataset
from django.utils import timezone
from factories import make_matrix_row, prepare_training, start_training
from job_queue import queued

from modal_shared.context_budget import DEFAULT_OUTPUT_TOKENS
from modal_shared.preparation import preparation_failure
from overbae.api.serializers import FinetuningJobSerializer
from overbae.innermind import runs
from overbae.models import (
    Capability,
    DeployedModel,
    EvalSet,
    FinetuningJob,
    FinetuningJobEval,
    Project,
    ProjectMembership,
    User,
)
from overbae.services import deployment, finetuning_eval, training_preparation, training_release
from overbae.services.datasets import paths as dataset_paths
from overbae.services.datasets import rows as dataset_rows
from overbae.services.finetuning_eval import (
    baseline_needs_base_deploy,
    reset_before_evals_for_retry,
    start_before_evals,
    sync_eval_scores,
    tick_job_evals,
)
from overbae.tasks.finetuning import export_training
from overbae.tasks.model_deployment import follow_training_evaluations
from overbae.tasks.training_preparation import inspect_preparation

pytestmark = [pytest.mark.django_db, pytest.mark.covers("plans")]
FIELDS = ("eval_incumbent_before", "eval_incumbent_after", "eval_model_before", "eval_model_after")


@pytest.fixture
def job(sft):
    project = Project.objects.create(name="Schedule", slug="schedule")
    user = User.objects.create_user(
        email="schedule@example.test", password="test", clerk_user_id="schedule"
    )
    ProjectMembership.objects.create(project=project, user=user)
    capability = Capability.objects.create(
        project=project, name="Support", slug="support", model="openai/gpt-5.6-sol"
    )
    training = frozen_dataset(project, TRAIN_ROWS, capability=capability)
    evaluation = frozen_dataset(
        project,
        [
            {"input": "held-out-1", "expected_output": "answer-1"},
            {"input": "held-out-2", "expected_output": "answer-2"},
        ],
        capability=capability,
    )
    eval_set = EvalSet.objects.create(project=project, name="Quality")
    eval_set.rows.add(make_matrix_row(eval_set.project))
    return FinetuningJob.objects.create(
        project=project,
        capability=capability,
        dataset=training,
        cell=training.active_cell,
        eval_dataset=evaluation,
        eval_cell=evaluation.active_cell,
        eval_set=eval_set,
        base_model="meta-llama/Llama-3.2-3B-Instruct",
        provider=FinetuningJob.Provider.MODAL,
        triggered_by=user,
        baseline_model=capability.model,
        eval_incumbent_before=True,
        eval_model_before=False,
        status=FinetuningJob.Status.PREPARING,
        requested_configuration={"runtime": training_release.current()},
    )


def trained(job, fake_modal) -> list[str]:
    """Start the fine-tune and return the GPU calls that made."""
    start_training(job)
    return [name for name in fake_modal.spawns() if name.startswith("sft_")]


def _serve_trained_model(job) -> DeployedModel:
    job.status = FinetuningJob.Status.SUCCEEDED
    job.output_model_name = "org/trained-model"
    job.save(update_fields=["status", "output_model_name"])
    return DeployedModel.objects.create(
        project=job.project,
        finetuning_job=job,
        model_id="ft-trained",
        status="ready",
        inference_url="https://inference.test",
    )


@pytest.mark.parametrize("choices", list(product([False, True], repeat=4)))
def test_every_schedule_runs_only_selected_models_at_the_selected_time(job, choices):
    for field, value in zip(FIELDS, choices, strict=True):
        setattr(job, field, value)
    job.save(update_fields=FIELDS)
    tick_job_evals(job)
    before = {
        kind
        for kind, enabled in (("baseline", choices[0]), ("model_before", choices[2]))
        if enabled
    }
    assert set(job.job_evals.values_list("kind", flat=True)) == before
    for row in job.job_evals.all():
        assert row.model_id == (
            job.baseline_model if row.kind == "baseline" else "meta-llama/llama-3.2-3b-instruct"
        )

    trained = _serve_trained_model(job)
    tick_job_evals(job)
    after = {
        kind
        for kind, enabled in (("incumbent_after", choices[1]), ("final", choices[3]))
        if enabled
    }
    assert set(job.job_evals.values_list("kind", flat=True)) == before | after
    for row in job.job_evals.filter(kind__in=after):
        assert row.model_id == (
            job.baseline_model if row.kind == "incumbent_after" else trained.model_id
        )
    tick_job_evals(job)
    assert job.job_evals.count() == len(before | after)


@pytest.mark.parametrize("hyperparameters", [{}, {"eval_max_items": 3}])
def test_every_training_evaluation_uses_the_complete_dataset(job, hyperparameters):
    source = [
        {"input": {"case": i, "mode": f"worker-{i // 300}"}, "expected_output": f"answer-{i}"}
        for i in range(900)
    ]
    evaluation = frozen_dataset(job.project, source, capability=job.capability)
    job.eval_dataset = evaluation
    job.eval_cell = evaluation.active_cell
    job.hyperparameters = hyperparameters
    for field in FIELDS:
        setattr(job, field, True)
    job.save()
    tick_job_evals(job)
    _serve_trained_model(job)
    tick_job_evals(job)

    assert set(job.job_evals.values_list("kind", flat=True)) == {
        "baseline",
        "model_before",
        "incumbent_after",
        "final",
    }
    for row in job.job_evals.select_related("eval_run").all():
        run = row.eval_run
        assert run.max_items == 0
        assert run.sampling == 1.0
        assert run.cell_id == evaluation.active_cell.id
        items = runs.selected_rows(run)
        assert [item.index for item in items] == list(range(900))
        assert [item.input for item in items] == [row["input"] for row in source]


@pytest.mark.parametrize("max_items,sampling", [(100, 1.0), (0, 0.5)])
def test_group_baseline_reuse_requires_full_dataset_coverage(job, max_items, sampling):
    job.group_id = job.id
    job.save(update_fields=["group_id"])
    tick_job_evals(job)
    sampled = job.job_evals.get(kind="baseline").eval_run
    sampled.max_items = max_items
    sampled.sampling = sampling
    sampled.save(update_fields=["max_items", "sampling"])
    sibling = FinetuningJob.objects.create(
        project=job.project,
        capability=job.capability,
        dataset=job.dataset,
        cell=job.cell,
        eval_dataset=job.eval_dataset,
        eval_cell=job.eval_cell,
        eval_set=job.eval_set,
        group_id=job.group_id,
        base_model=job.base_model,
        provider=job.provider,
        baseline_model=job.baseline_model,
        eval_incumbent_before=True,
        eval_model_before=False,
        status=job.status,
    )
    tick_job_evals(sibling)
    run = sibling.job_evals.get(kind="baseline").eval_run
    assert run.id != sampled.id
    assert run.max_items == 0
    assert run.sampling == 1.0
    sampled.refresh_from_db()
    assert (sampled.max_items, sampled.sampling) == (max_items, sampling)


def test_after_only_never_starts_a_baseline_job(job):
    job.eval_incumbent_before = False
    job.eval_model_before = False
    job.eval_incumbent_after = True
    assert baseline_needs_base_deploy(job) is False
    start_before_evals(job)
    assert not job.job_evals.exists()


def test_retry_preserves_eval_results_and_resets_failed_before_links(job):
    tick_job_evals(job)
    row = job.job_evals.get(kind="baseline")
    run = row.eval_run
    row.status = FinetuningJobEval.Status.FAILED
    row.save(update_fields=["status"])
    job.progress = {"before_evals_started_at": 1}
    reset_before_evals_for_retry(job)
    assert not job.job_evals.exists()
    run.refresh_from_db()
    assert "before_evals_started_at" not in job.progress


def test_evaluation_choices_are_immutable_after_setup_starts(job):
    serializer = FinetuningJobSerializer(job, data={"eval_incumbent_before": False}, partial=True)
    assert not serializer.is_valid()
    assert "eval_incumbent_before" in serializer.errors


def test_baseline_selection_starts_without_waiting_for_completion(job):
    start_before_evals(job)
    row = job.job_evals.get(kind="baseline")
    assert row.status != FinetuningJobEval.Status.COMPLETED
    assert job.progress["before_evals_started_at"]


def test_submission_starts_training_while_baseline_eval_is_running(job, fake_modal):
    prepare_training(job, fake_modal)
    assert len(trained(job, fake_modal)) == 1
    assert job.status == "running"
    assert job.remote_job_id
    assert job.job_evals.get(kind="baseline").status != FinetuningJobEval.Status.COMPLETED


def test_failed_baseline_eval_does_not_block_training(job, fake_modal):
    tick_job_evals(job)
    job.job_evals.update(status=FinetuningJobEval.Status.FAILED)
    prepare_training(job, fake_modal)
    assert len(trained(job, fake_modal)) == 1
    assert job.status == "running"


def test_a_launched_job_prepares_its_data_before_the_gpu_starts(job, fake_modal):
    assert trained(job, fake_modal) == []
    assert job.status == "preparing" and not queued(export_training)
    assert queued(inspect_preparation) == [
        {"preparation_id": str(training_preparation.for_job(job).pk)}
    ]
    prepare_training(job, fake_modal)
    assert len(trained(job, fake_modal)) == 1 and job.status == "running"


def test_preprocessing_worker_failure_preserves_actionable_error_and_never_submits_gpu(
    job, fake_modal
):
    from modal_shared.stacks import TRAIN_FUNCTION_NAMES

    failure = preparation_failure("worker_out_of_date")
    for name in TRAIN_FUNCTION_NAMES.values():
        fake_modal.deploy(
            job.requested_configuration["runtime"]["app"],
            f"prepare_{name}",
            lambda *_, **__: failure,
        )
    preparation = training_preparation.for_job(job)
    training_preparation.advance(preparation.id)
    training_preparation.advance(preparation.id)
    job.max_retries = 0
    job.save(update_fields=["max_retries"])

    assert trained(job, fake_modal) == []
    assert job.status == "failed"
    assert job.error_message == failure["error"]
    assert FinetuningJobSerializer(job).data["error_message"] == failure["error"]
    assert not job.remote_job_id and not job.job_evals.exists()


@pytest.mark.parametrize("existing_waiter", [False, True])
@pytest.mark.parametrize("cancel_pending", [False, True])
def test_unresolved_baseline_does_not_change_running_training(
    job, fake_modal, existing_waiter, cancel_pending, fake_llm
):
    fake_llm.catalog_models = []
    job.eval_incumbent_before = False
    job.eval_model_before = True
    job.max_retries = 0
    job.save()
    baseline = DeployedModel.objects.create(
        project=job.project,
        model_id=deployment.base_model_slug(deployment.get_hf_base(job.base_model)),
        status="failed",
        deployment_dispatching=True,
        deployment_cancel_pending=cancel_pending,
        deployment_call_id="fc-old" if cancel_pending else "",
    )
    if cancel_pending:
        old = fake_modal.adopt("fc-old", "pre_warm", state="cancelled")
        old.children.append(fake_modal.adopt("fc-stuck", "gpu"))
        fake_modal.calls.pop("fc-stuck")
    if existing_waiter:
        baseline.deployment_waiters.add(job)
    prepare_training(job, fake_modal)

    trained(job, fake_modal)
    assert job.status == "running"
    deployment.ensure_baseline_deployment(str(job.pk))
    baseline.refresh_from_db()
    assert baseline.status == "failed"
    assert baseline.deployment_dispatching
    assert not baseline.deployment_notify
    assert baseline.deployment_attempts == 0

    job.refresh_from_db()
    assert job.job_evals.get(kind="model_before").status == "failed"
    assert job.status == "running"
    assert not job.error_message
    assert [
        n for n in fake_modal.spawns() if not n.startswith(("sft_", "prepare_", "fetch_"))
    ] == []
    assert fake_modal.cancelled == []


@pytest.mark.parametrize("weights_gone", [False, True])
def test_a_shared_base_model_is_booted_before_an_evaluation_relies_on_it(
    job, fake_modal, serving, fake_llm, weights_gone
):
    fake_llm.catalog_models = []
    job.eval_incumbent_before = False
    job.eval_model_before = True
    job.save()
    base = DeployedModel.objects.create(
        project=job.project,
        model_id=deployment.base_model_slug(deployment.get_hf_base(job.base_model)),
        base_model_id=job.base_model,
        status="ready",
        deployment_stage="ready",
        weights_path="/weights/base",
        inference_url="https://inference.test",
        gpu_type="L4",
        max_model_len=4096,
    )

    def advance():
        DeployedModel.objects.filter(pk=base.pk).update(deployment_next_poll_at=timezone.now())
        deployment.advance_deployment(base.pk)
        base.refresh_from_db()

    start_before_evals(job)
    assert not job.job_evals.exists()
    base.refresh_from_db()
    assert base.deployment_stage == "warm"
    if weights_gone:
        DeployedModel.objects.filter(pk=base.pk).update(deployment_call_id="fc-boot")
        fake_modal.adopt(
            "fc-boot", "pre_warm", state="failed", error=RuntimeError("weights missing")
        )
        advance()
        assert base.deployment_stage == "base"
        assert not job.job_evals.exists()
    for _ in range(10):
        if job.job_evals.exists():
            break
        advance()

    assert job.job_evals.get(kind="model_before").eval_run.model_ref.model_id == base.model_id
    assert ("fetch_base_model" in fake_modal.spawns()) is weights_gone
    started = len(fake_modal.spawns())
    follow_training_evaluations(str(job.pk))
    base.refresh_from_db()
    assert base.status == "ready"
    assert len(fake_modal.spawns()) == started


def test_eval_score_sync_does_not_overwrite_newer_deployment_progress(job):
    saved = {
        "baseline_deployment": {"stage": "warm", "label": "Booting and verifying"},
        "activity": [{"ts": 1, "message": "Baseline evaluation: Booting and verifying"}],
        "train_loss": 0.4,
    }
    FinetuningJob.objects.filter(pk=job.pk).update(progress=saved)
    sync_eval_scores(job)
    job.refresh_from_db()
    assert job.progress == {**saved, "judge_evals": []}


def test_following_evaluations_does_not_provision_an_unavailable_baseline(job, fake_llm):
    fake_llm.catalog_models = []
    job.status = FinetuningJob.Status.RUNNING
    job.eval_incumbent_before = False
    job.eval_model_before = True
    job.progress = {"before_evals_started_at": 1}
    job.save(update_fields=["status", "progress", "eval_incumbent_before", "eval_model_before"])

    follow_training_evaluations(str(job.pk))

    assert not DeployedModel.objects.filter(deployment_waiters=job).exists()


@pytest.mark.parametrize("incumbent", [False, True])
def test_starting_model_uses_openrouter_without_provisioning_inference(job, fake_llm, incumbent):
    from django.core.cache import cache

    fake_llm.catalog_models = ["qwen/qwen3.5-9b"]
    job.base_model = "Qwen/Qwen3.5-9B"
    job.eval_incumbent_before = incumbent
    job.eval_model_before = not incumbent
    job.baseline_model = ""
    job.capability = None
    job.save()
    start_before_evals(job)
    row = job.job_evals.get(kind="baseline" if incumbent else "model_before")
    ref = row.eval_run.model_ref
    assert row.model_id == ref.model_id == "qwen/qwen3.5-9b"
    assert ref.base_url == "https://openrouter.ai/api/v1"
    assert ref.api_key_ref == "OPENROUTER_API_KEY"
    assert ref.params == {"max_tokens": DEFAULT_OUTPUT_TOKENS}
    assert not baseline_needs_base_deploy(job)
    assert deployment.ensure_baseline_deployment(str(job.pk)) is None
    assert not DeployedModel.objects.exists()

    fake_llm.catalog_models = []
    cache.clear()
    assert not baseline_needs_base_deploy(job)
    start_before_evals(job)
    assert job.job_evals.count() == 1
    assert not DeployedModel.objects.exists()


def test_missing_openrouter_model_records_unavailability_without_provisioning(job, fake_llm):
    from django.core.cache import cache

    fake_llm.catalog_models = []
    job.eval_model_before = True
    job.eval_incumbent_before = False
    job.save()
    start_before_evals(job)
    assert deployment.ensure_baseline_deployment(str(job.pk)) is None
    assert not DeployedModel.objects.exists()
    row = job.job_evals.get(kind="model_before")
    assert row.status == "failed"
    assert "unavailable" in row.error_message

    fake_llm.catalog_models = None
    cache.clear()
    assert not baseline_needs_base_deploy(job)


def test_the_chosen_eval_route_survives_a_later_catalog_change(job, fake_llm):
    from django.core.cache import cache

    fake_llm.catalog_models = ["qwen/qwen3.5-9b"]
    job.base_model = "Qwen/Qwen3.5-9B"
    job.eval_model_before = True
    job.eval_incumbent_before = False
    job.save()
    finetuning_eval.ensure_target_eval(job, kind="model_before")
    fake_llm.catalog_models = []
    cache.clear()
    finetuning_eval.ensure_target_eval(job, kind="model_before")

    [row] = job.job_evals.filter(kind="model_before")
    ref = row.eval_run.model_ref
    assert ref.model_id == "qwen/qwen3.5-9b"
    assert ref.api_key_ref == "OPENROUTER_API_KEY"


def test_retry_can_use_openrouter_instead_of_failed_baseline_deployment(job):
    baseline = DeployedModel.objects.create(
        project=job.project,
        model_id="base--failed",
        status="failed",
        deployment_dispatching=True,
    )
    baseline.deployment_waiters.add(job)
    FinetuningJobEval.objects.create(job=job, kind="model_before", status="failed")
    reset_before_evals_for_retry(job)
    baseline.refresh_from_db()
    assert baseline.status == "failed"
    assert baseline.deployment_dispatching
    assert not baseline.deployment_waiters.exists()
    assert not job.job_evals.exists()


def test_openrouter_starting_model_does_not_change_trained_checkpoint_route(job):
    job.eval_model_before = True
    job.eval_incumbent_before = False
    job.save()
    tick_job_evals(job)
    before = job.job_evals.get(kind="model_before")
    assert before.eval_run.model_ref.api_key_ref == "OPENROUTER_API_KEY"
    job.status = "succeeded"
    job.output_model_name = "trained-checkpoint"
    job.save()
    tick_job_evals(job)
    assert not job.job_evals.filter(kind="final").exists()
    deployed = DeployedModel.objects.create(
        project=job.project,
        finetuning_job=job,
        model_id="ft-trained",
        status="ready",
        inference_url="https://inference.test",
    )
    tick_job_evals(job)
    after = job.job_evals.get(kind="final")
    assert after.model_id == deployed.model_id
    assert after.eval_run.model_ref.api_key_ref == "INFERENCE_API_KEY"
    assert after.eval_run.cell_id == before.eval_run.cell_id
    assert after.eval_run.matrix == before.eval_run.matrix


def test_base_before_can_supply_the_comparison_without_incumbent_eval(job):
    job.eval_incumbent_before = False
    job.eval_model_before = True
    job.save(update_fields=["eval_incumbent_before", "eval_model_before"])
    tick_job_evals(job)
    before = job.job_evals.get(kind="model_before")
    before.aggregate_score = 0.4
    before.save(update_fields=["aggregate_score"])
    after = FinetuningJobEval.objects.create(job=job, kind="final", aggregate_score=0.7)
    sync_eval_scores(job)
    after.refresh_from_db()
    assert after.baseline_delta == pytest.approx(0.3)


def test_after_evals_reuse_the_pinned_data_and_graders(job):
    tick_job_evals(job)
    before = job.job_evals.get(kind="baseline").eval_run
    job.eval_set.rows.update(source="The output names a refund policy.")
    job.status = FinetuningJob.Status.SUCCEEDED
    job.output_model_name = "org/trained-model"
    job.eval_incumbent_after = True
    tick_job_evals(job)
    for row in job.job_evals.exclude(kind="baseline").select_related("eval_run"):
        assert row.eval_run.cell_id == before.cell_id
        assert row.eval_run.matrix == before.matrix


def serializer_for(job, **choices):
    return FinetuningJobSerializer(
        data={
            "project": str(job.project_id),
            "capability": str(job.capability_id) if job.capability_id else None,
            "dataset": str(job.dataset_id),
            "eval_dataset": str(job.eval_dataset_id),
            "eval_set": str(job.eval_set_id),
            "base_model": job.base_model,
            **choices,
        },
        context={"request": SimpleNamespace(user=job.triggered_by)},
    )


def test_api_persists_all_four_choices_and_incumbent_snapshot(job):
    serializer = serializer_for(job, **dict.fromkeys(FIELDS, True))
    assert serializer.is_valid(), serializer.errors
    created = serializer.save()
    assert all(getattr(created, field) for field in FIELDS)
    assert created.baseline_model == job.capability.model


def test_selected_judge_is_persisted_and_frozen_without_editing_the_set(job):
    selected = "gpt-5.6-luna"
    serializer = serializer_for(job, eval_judge_model=selected)
    assert serializer.is_valid(), serializer.errors
    assert serializer.save().eval_judge_model == selected
    job.eval_judge_model = selected
    job.save(update_fields=["eval_judge_model"])
    tick_job_evals(job)
    before = job.job_evals.get(kind="baseline").eval_run
    assert before.judge_model == selected
    job.status = "succeeded"
    job.output_model_name = "org/trained-model"
    job.eval_incumbent_after = True
    tick_job_evals(job)
    for row in job.job_evals.exclude(kind="baseline").select_related("eval_run"):
        assert row.eval_run.judge_model == selected


@pytest.mark.parametrize("same_judge", [True, False])
def test_shared_baseline_requires_the_same_run_judge(job, same_judge):
    job.group_id = job.id
    job.eval_judge_model = "gpt-5.6-luna"
    job.save(update_fields=["group_id", "eval_judge_model"])
    tick_job_evals(job)
    baseline = job.job_evals.get(kind="baseline").eval_run_id
    sibling = FinetuningJob.objects.create(
        project=job.project,
        capability=job.capability,
        dataset=job.dataset,
        cell=job.cell,
        eval_dataset=job.eval_dataset,
        eval_cell=job.eval_cell,
        eval_set=job.eval_set,
        group_id=job.group_id,
        base_model=job.base_model,
        provider=job.provider,
        baseline_model=job.baseline_model,
        eval_incumbent_before=True,
        eval_model_before=False,
        status=job.status,
        eval_judge_model=job.eval_judge_model if same_judge else "claude-sonnet-5",
    )
    tick_job_evals(sibling)
    assert (sibling.job_evals.get(kind="baseline").eval_run_id == baseline) is same_judge


def test_job_judge_cannot_change_after_creation(job):
    serializer = FinetuningJobSerializer(
        job,
        data={"eval_judge_model": "gpt-5.6-luna"},
        partial=True,
        context={"request": SimpleNamespace(user=job.triggered_by)},
    )
    assert not serializer.is_valid()
    assert "eval_judge_model" in serializer.errors


def test_new_job_uses_codebase_benchmark_even_when_live_model_is_deleted(job):
    live = DeployedModel.objects.create(
        project=job.project, finetuning_job=job, model_id="ft-old-live", status="deleted"
    )
    job.capability.active_model = live
    job.capability.save(update_fields=["active_model"])
    serializer = serializer_for(job, eval_incumbent_before=True)
    assert serializer.is_valid(), serializer.errors
    assert serializer.save().baseline_model == job.capability.model


def test_new_job_pins_selected_trained_benchmark_for_before_and_after_evals(job):
    benchmark = DeployedModel.objects.create(
        project=job.project,
        finetuning_job=job,
        model_id="ft-benchmark",
        status="ready",
        inference_url="https://inference.test",
    )
    job.capability.benchmark_model = benchmark
    job.capability.save(update_fields=["benchmark_model"])
    serializer = serializer_for(
        job,
        eval_incumbent_before=True,
        eval_incumbent_after=True,
        eval_model_before=False,
        eval_model_after=False,
    )
    assert serializer.is_valid(), serializer.errors
    created = serializer.save()
    assert created.baseline_model == benchmark.model_id
    job.capability.benchmark_model = None
    job.capability.save(update_fields=["benchmark_model"])
    created.refresh_from_db()
    assert finetuning_eval.resolve_baseline_model(created) == benchmark.model_id
    tick_job_evals(created)
    created.status = "succeeded"
    created.save(update_fields=["status"])
    tick_job_evals(created)
    assert set(created.job_evals.values_list("kind", "model_id")) == {
        ("baseline", benchmark.model_id),
        ("incumbent_after", benchmark.model_id),
    }


def test_unavailable_benchmark_cannot_start_incumbent_evaluations(job):
    benchmark = DeployedModel.objects.create(
        project=job.project, finetuning_job=job, model_id="ft-unavailable", status="deleted"
    )
    job.capability.benchmark_model = benchmark
    job.capability.save(update_fields=["benchmark_model"])
    serializer = serializer_for(job, eval_incumbent_before=True)
    assert not serializer.is_valid()
    assert "benchmark model is unavailable" in str(serializer.errors)
    serializer = serializer_for(job, eval_incumbent_before=False, eval_incumbent_after=False)
    assert serializer.is_valid(), serializer.errors


def test_run_specific_benchmark_is_pinned_without_changing_capability(job):
    benchmark = DeployedModel.objects.create(
        project=job.project,
        finetuning_job=job,
        model_id="ft-run-benchmark",
        status="ready",
        inference_url="https://inference.test",
    )
    serializer = serializer_for(
        job,
        baseline_model=benchmark.model_id,
        eval_incumbent_before=True,
        eval_incumbent_after=True,
        eval_model_before=False,
        eval_model_after=False,
    )
    assert serializer.is_valid(), serializer.errors
    created = serializer.save()
    job.capability.refresh_from_db()
    assert job.capability.benchmark_model_id is None
    assert job.capability.active_model_id is None
    assert created.baseline_model == benchmark.model_id
    tick_job_evals(created)
    created.status = "succeeded"
    created.save(update_fields=["status"])
    tick_job_evals(created)
    assert set(created.job_evals.values_list("kind", "model_id")) == {
        ("baseline", benchmark.model_id),
        ("incumbent_after", benchmark.model_id),
    }


def test_run_can_select_codebase_incumbent_over_capability_default(job):
    benchmark = DeployedModel.objects.create(
        project=job.project, finetuning_job=job, model_id="ft-default", status="ready"
    )
    job.capability.benchmark_model = benchmark
    job.capability.save(update_fields=["benchmark_model"])
    serializer = serializer_for(job, baseline_model=job.capability.model)
    assert serializer.is_valid(), serializer.errors
    assert serializer.save().baseline_model == job.capability.model
    job.capability.refresh_from_db()
    assert job.capability.benchmark_model_id == benchmark.id


@pytest.mark.parametrize("kind", ["foreign", "infrastructure", "deleted", "unknown", "blank"])
def test_run_rejects_invalid_benchmark_selection(job, kind):
    model_id = "" if kind == "blank" else "ft-benchmark"
    if kind not in {"unknown", "blank"}:
        DeployedModel.objects.create(
            project=Project.objects.create(name="other") if kind == "foreign" else job.project,
            finetuning_job=None if kind == "infrastructure" else job,
            model_id=model_id,
            status="deleted" if kind == "deleted" else "ready",
        )
    serializer = serializer_for(job, baseline_model=model_id)
    assert not serializer.is_valid()
    assert "baseline_model" in serializer.errors


def test_run_benchmark_cannot_change_after_creation(job):
    serializer = FinetuningJobSerializer(
        job,
        data={"baseline_model": "ft-replacement"},
        partial=True,
        context={"request": SimpleNamespace(user=job.triggered_by)},
    )
    assert not serializer.is_valid()
    assert "baseline_model" in serializer.errors


def test_run_without_capability_can_benchmark_a_trained_model(job):
    benchmark = DeployedModel.objects.create(
        project=job.project, finetuning_job=job, model_id="ft-unbound-benchmark", status="ready"
    )
    job.capability = None
    serializer = serializer_for(job, baseline_model=benchmark.model_id, eval_incumbent_before=True)
    assert serializer.is_valid(), serializer.errors
    created = serializer.save()
    assert created.baseline_model == benchmark.model_id
    assert created.capability_id is None
    assert created.eval_incumbent_before


def test_no_incumbent_defaults_to_base_before_and_trained_after(job):
    job.capability = None
    serializer = serializer_for(job)
    assert serializer.is_valid(), serializer.errors
    created = serializer.save()
    assert [getattr(created, field) for field in FIELDS] == [False, False, True, True]


def test_matched_base_is_default_even_when_an_incumbent_exists(job):
    serializer = serializer_for(job)
    assert serializer.is_valid(), serializer.errors
    created = serializer.save()
    assert [getattr(created, field) for field in FIELDS] == [False, False, True, True]


def test_overlap_is_recorded_without_blocking_submission(job, fake_modal):
    overlapping = frozen_dataset(job.project, TRAIN_ROWS, capability=job.capability)
    job.eval_dataset = overlapping
    job.eval_cell = overlapping.active_cell
    job.save(update_fields=["eval_dataset", "eval_cell"])
    prepare_training(job, fake_modal)

    trained(job, fake_modal)
    assert job.status == "running"
    assert job.events.filter(data__overlap_count=len(TRAIN_ROWS)).exists()


def test_before_after_reuses_prompt_snapshot_and_prefers_matched_base(job):
    job.eval_model_before = True
    job.capability.improvement_metadata = {"system_prompt": "Pinned instruction"}
    job.capability.save()
    job.save()
    tick_job_evals(job)
    job.capability.improvement_metadata = {"system_prompt": "Later instruction"}
    job.capability.save()
    job.status = "succeeded"
    job.output_model_name = "trained-model"
    job.save()
    tick_job_evals(job)
    assert finetuning_eval.comparison_eval(job).kind == "model_before"
    for row in job.job_evals.select_related("eval_run"):
        assert row.eval_run.params["system_prompt"] == "Pinned instruction"


def test_cannot_request_an_incumbent_eval_without_an_incumbent(job):
    job.capability = None
    serializer = serializer_for(job, eval_incumbent_after=True)
    assert not serializer.is_valid()
    assert "eval_incumbent_after" in serializer.errors


def test_all_evaluations_can_be_disabled(job):
    serializer = serializer_for(job, **dict.fromkeys(FIELDS, False))
    assert serializer.is_valid(), serializer.errors
    created = serializer.save()
    tick_job_evals(created)
    assert not created.job_evals.exists()
    start_before_evals(created)
    assert not created.job_evals.exists()


@pytest.mark.parametrize("field", ["eval_dataset", "eval_set"])
def test_disabled_evaluations_do_not_require_evaluation_inputs(job, field):
    serializer = serializer_for(job, **dict.fromkeys(FIELDS, False))
    serializer.initial_data.pop(field)
    assert serializer.is_valid(), serializer.errors


@pytest.mark.parametrize("changed", [None, "cell", "matrix", "prompt"])
def test_shared_baseline_requires_identical_pinned_inputs(job, changed):
    job.group_id = job.id
    job.eval_judge_model = "gpt-5.6-luna"
    job.save(update_fields=["group_id", "eval_judge_model"])
    tick_job_evals(job)
    baseline = job.job_evals.get(kind="baseline").eval_run_id
    sibling = FinetuningJob.objects.create(
        project=job.project,
        capability=job.capability,
        dataset=job.dataset,
        cell=job.cell,
        eval_dataset=job.eval_dataset,
        eval_cell=job.eval_cell,
        eval_set=job.eval_set,
        group_id=job.group_id,
        base_model=job.base_model,
        provider=job.provider,
        baseline_model=job.baseline_model,
        eval_incumbent_before=True,
        eval_model_before=False,
        status=job.status,
        eval_judge_model=job.eval_judge_model,
    )
    if changed == "cell":
        cell = job.eval_cell
        source = dataset_rows.frame_path(cell)
        cell.pk = None
        cell.position += 1
        cell.save()
        destination = dataset_paths.cell_path(cell.dataset_id, cell.id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        sibling.eval_cell = cell
        sibling.save(update_fields=["eval_cell"])
    elif changed == "matrix":
        matrix = job.eval_set.rows.first()
        matrix.name = "Changed rubric"
        matrix.save(update_fields=["name"])
    elif changed == "prompt":
        baseline_run = job.job_evals.get(kind="baseline").eval_run
        baseline_run.params = {
            **baseline_run.params,
            "system_prompt": "Different pinned instructions",
        }
        baseline_run.save(update_fields=["params"])
    tick_job_evals(sibling)
    assert (sibling.job_evals.get(kind="baseline").eval_run_id == baseline) is (changed is None)
