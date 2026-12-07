from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from asgiref.sync import async_to_sync
from conftest import TRAIN_ROWS, frozen_dataset
from django.db import transaction
from mcp_fixtures import call_tool, training_setup

from modal_shared.preparation import preparation_failure
from overbae.core.errors import InputValidationError
from overbae.models import (
    APIToken,
    Dataset,
    DeployedModel,
    FinetuningJob,
    Project,
    ProjectMembership,
    TrainingPreparation,
    User,
)
from overbae.services.finetuning_mcp import launch_finetune
from overbae.services.mcp import tools_finetuning
from overbae.services.mcp.catalog import CATALOG
from overbae.services.mcp.context import MCPContext, bind_context
from overbae.services.mcp.resources import read_resource
from overbae.services.training_cancellation import cancel as cancel_training

pytestmark = [pytest.mark.django_db, pytest.mark.covers("mcp-surface")]


def _context(*, permission: str | list[str] = "read") -> MCPContext:
    user = User.objects.create_user(
        email=f"mcp-ft-{uuid.uuid4().hex[:8]}@test.com",
        password="pw",
        clerk_user_id=f"clerk_{uuid.uuid4().hex}",
    )
    project = Project.objects.create(
        name="Fine tuning", slug=f"ft-{uuid.uuid4().hex[:8]}", owner=user
    )
    ProjectMembership.objects.create(user=user, project=project)
    permissions = [permission] if isinstance(permission, str) else permission
    token = APIToken(scope={"scope": "project", "permission": permissions})
    return MCPContext(
        user=user, token=token, project=project, inference_base_url="http://testserver/api/v1"
    )


def _call(name: str, arguments: dict, context: MCPContext):
    return call_tool(name, arguments, context)


@pytest.mark.covers("privacy")
@pytest.mark.parametrize("tool", ["prepare_training_data", "retry_deployment"])
@pytest.mark.parametrize("known", [True, False])
def test_preparation_and_deployment_errors_are_safe_for_agents(monkeypatch, tool, known):
    context = _context(permission=["read", "write"])
    _, train, _, _ = training_setup(context)
    private = "Traceback: /srv/private/worker.py provider_token=hidden"
    detail = "The previous operation has not stopped." if known else private
    failure = InputValidationError(detail) if known else ValueError(detail)
    if tool == "prepare_training_data":
        monkeypatch.setattr(tools_finetuning, "begin_preparation", Mock(side_effect=failure))
        arguments = {
            "dataset": str(train.id),
            "base_model": "Qwen/Qwen3.5-9B",
            "context_length": 4096,
        }
    else:
        job = FinetuningJob.objects.create(
            project=context.project, dataset=train, status="succeeded", remote_job_id="remote"
        )
        deployed = DeployedModel.objects.create(
            project=context.project, finetuning_job=job, status="failed", model_id="retry-error"
        )
        monkeypatch.setattr("overbae.api.credit_gate.require_credits", lambda _: None)
        monkeypatch.setattr(tools_finetuning, "retry_deployment", Mock(side_effect=failure))
        arguments = {"deployment": str(deployed.id)}
    result = _call(tool, arguments, context)
    assert result.isError
    assert private not in json.dumps(result.structuredContent)
    if known:
        assert result.structuredContent["error"]["message"] == detail
    else:
        assert result.structuredContent["error"]["code"] == "internal_error"


@pytest.mark.covers("authentication")
def test_catalog_has_finetuning_tools_and_read_only_keys_hide_writes():
    names = {
        "check_finetune_readiness",
        "prepare_training_data",
        "estimate_finetune",
        "start_finetune",
        "retry_deployment",
        "set_active_model",
        "set_benchmark_model",
        "run_inference",
        "get_model_swap_prompt",
    }
    assert names <= {definition.name for definition in CATALOG.definitions()}
    read_only = {"check_finetune_readiness", "estimate_finetune", "get_model_swap_prompt"}
    assert names - read_only >= {
        tool.name for tool in CATALOG.tools(frozenset({"write"})) if tool.name in names
    }
    assert (names - read_only).isdisjoint(tool.name for tool in CATALOG.tools(frozenset({"read"})))
    assert {tool.name for tool in CATALOG.tools(frozenset({"read"}))} >= {
        "check_finetune_readiness",
        "estimate_finetune",
    }


def test_exact_preparation_has_pollable_project_scoped_receipt(settings, monkeypatch):
    settings.FINETUNING_BACKEND = "modal"
    context = _context(permission=["read", "write", "train"])
    dataset = frozen_dataset(context.project, TRAIN_ROWS, contract="train")
    monkeypatch.setattr(tools_finetuning.inspect_preparation, "delay", lambda *a: None)
    result = _call(
        "prepare_training_data",
        {"dataset": str(dataset.id), "base_model": "Qwen/Qwen3.5-9B", "context_length": 4096},
        context,
    )
    assert not result.isError, result.structuredContent
    receipt = result.structuredContent["job"]
    assert receipt["kind"] == "training_preparation"
    training = result.structuredContent["training_job"]
    assert training["kind"] == "finetune_job" and training["status"] == "preprocessing"
    visible = _call("get_job", {"kind": training["kind"], "id": training["id"]}, context)
    assert not visible.isError, visible.structuredContent
    poll = _call("get_job", {"kind": receipt["kind"], "id": receipt["id"]}, context)
    assert not poll.isError, poll.structuredContent
    assert poll.structuredContent["details"]["training_job"] == training["id"]

    async def resource():
        with bind_context(context):
            contents = list(
                await read_resource(f"overmind://jobs/training_preparation/{receipt['id']}")
            )
        return json.loads(contents[0].content)

    assert async_to_sync(resource)()["status"] == "queued"
    failure = preparation_failure("worker_out_of_date")
    TrainingPreparation.objects.filter(pk=receipt["id"]).update(
        state="failed", report=failure, error=failure["error"]
    )
    failed = _call("get_job", {"kind": receipt["kind"], "id": receipt["id"]}, context)
    assert not failed.isError
    assert failed.structuredContent["status"] == "failed"
    assert failed.structuredContent["job_error"] == failure["error"]
    assert failed.structuredContent["progress"] == failure
    assert async_to_sync(resource)()["error"] == failure["error"]
    other = _context()
    denied = _call("get_job", {"kind": receipt["kind"], "id": receipt["id"]}, other)
    assert denied.isError


def test_preparation_after_a_cancel_returns_the_new_training_job(settings, monkeypatch):
    settings.FINETUNING_BACKEND = "modal"
    context = _context(permission=["read", "write", "train"])
    dataset = frozen_dataset(context.project, TRAIN_ROWS, contract="train")
    monkeypatch.setattr(tools_finetuning.inspect_preparation, "delay", lambda *a: None)
    arguments = {
        "dataset": str(dataset.id),
        "base_model": "Qwen/Qwen3.5-9B",
        "context_length": 4096,
    }
    first = _call("prepare_training_data", arguments, context).structuredContent
    cancel_training(FinetuningJob.objects.get(pk=first["training_job"]["id"]))

    again = _call("prepare_training_data", arguments, context)
    assert not again.isError, again.structuredContent
    training = again.structuredContent["training_job"]
    assert training["id"] != first["training_job"]["id"]
    assert training["status"] == "preprocessing"
    receipt = again.structuredContent["job"]
    poll = _call("get_job", {"kind": receipt["kind"], "id": receipt["id"]}, context)
    assert poll.structuredContent["details"]["training_job"] == training["id"]


def test_readiness_rejects_wrong_intent():
    context = _context()
    wrong_intent = Dataset.objects.create(
        project=context.project,
        name="Eval-shaped",
        intent=Dataset.Intent.EVAL,
    )
    result = _call("check_finetune_readiness", {"dataset": str(wrong_intent.id)}, context)
    assert result.isError is True
    assert result.structuredContent["error"]["code"] == "dataset_intent_mismatch"

    pending = Dataset.objects.create(
        project=context.project,
        name="Pending train",
        intent=Dataset.Intent.PENDING,
    )
    result = _call("estimate_finetune", {"dataset": str(pending.id), "base_model": "x"}, context)
    assert result.isError is True
    assert result.structuredContent["error"]["code"] == "dataset_intent_mismatch"


def test_readiness_treats_legacy_ft_as_train():
    context = _context()
    dataset = Dataset.objects.create(
        project=context.project,
        name="trading-decision-ft-text",
        intent="ft",
    )
    result = _call("check_finetune_readiness", {"dataset": str(dataset.id)}, context)
    assert result.isError is False
    assert result.structuredContent["dataset"]["intent"] == "train"
    estimate = _call(
        "estimate_finetune",
        {"dataset": str(dataset.id), "base_model": "x"},
        context,
    )
    assert estimate.isError is True
    assert estimate.structuredContent["error"]["code"] == "finetune_not_ready"


def test_readiness_classifies_selected_capability_and_defers_to_data_for_none(fake_llm):
    context = _context()
    capability, dataset, _, _ = training_setup(context)
    capability.description = "Write Python code."
    capability.save(update_fields=["description"])
    fake_llm.decide = lambda _key, _question: "code_generation"
    fake_llm.on("Classify the task an AI capability", '{"task_type":"code_generation"}')
    selected = _call(
        "check_finetune_readiness",
        {"dataset": str(dataset.id), "capability": str(capability.id)},
        context,
    )
    unassigned = _call("check_finetune_readiness", {"dataset": str(dataset.id)}, context)

    assert not selected.isError, selected.structuredContent
    assert not unassigned.isError, unassigned.structuredContent
    assert selected.structuredContent["task_type"] == "code_generation"
    assert selected.structuredContent["task_type_source"] == "capability"
    assert selected.structuredContent["assessment"]["task_suitability"] == "unmeasured"
    assert selected.structuredContent["assessment"]["technical"] == (
        "pass" if selected.structuredContent["ready"] else "blocked"
    )
    assert unassigned.structuredContent["task_type_source"] == "heuristic"
    definition = next(
        item for item in CATALOG.definitions() if item.name == "check_finetune_readiness"
    )
    assert definition.cost_class == "llm"


@pytest.mark.covers("tenancy")
def test_cross_project_references_are_not_resolved():
    context = _context()
    other = _context()
    dataset = Dataset.objects.create(
        project=other.project,
        name="Other train",
        intent=Dataset.Intent.TRAIN,
    )
    deployment = DeployedModel.objects.create(
        project=other.project,
        model_id="ft-other",
        status=DeployedModel.Status.READY,
    )
    estimate = _call(
        "estimate_finetune",
        {"dataset": str(dataset.id), "base_model": "Qwen/Qwen2.5-7B-Instruct"},
        context,
    )
    write_context = MCPContext(
        user=context.user,
        token=APIToken(scope={"scope": "project", "permission": ["write"]}),
        project=context.project,
    )
    active = _call(
        "set_active_model",
        {"capability": "missing", "deployment": str(deployment.id)},
        write_context,
    )
    assert estimate.structuredContent["error"]["code"] == "dataset_not_found"
    assert active.structuredContent["error"]["code"] == "capability_not_found"


def test_retry_rejects_deployment_without_usable_finetune_job():
    context = _context(permission=["read", "write"])
    train = Dataset.objects.create(
        project=context.project, name="Train", intent=Dataset.Intent.TRAIN
    )
    job = FinetuningJob.objects.create(
        project=context.project,
        dataset=train,
        base_model="Qwen/Qwen2.5-7B-Instruct",
        status=FinetuningJob.Status.RUNNING,
    )
    deployment = DeployedModel.objects.create(
        project=context.project,
        finetuning_job=job,
        model_id="ft-no-checkpoint",
        status=DeployedModel.Status.FAILED,
    )

    result = _call("retry_deployment", {"deployment": str(deployment.id)}, context)

    assert result.isError is True
    assert result.structuredContent["error"]["code"] == "finetune_not_ready"


def test_set_active_model_validates_ready_same_project_and_clear(monkeypatch):
    context = _context(permission=["read", "write"])
    capability, train, _, _ = training_setup(context)
    deployment = DeployedModel.objects.create(
        project=context.project,
        model_id="ft-active",
        status=DeployedModel.Status.READY,
    )
    set_result = _call(
        "set_active_model",
        {"capability": str(capability.id), "deployment": str(deployment.id)},
        context,
    )
    capability.refresh_from_db()
    assert set_result.isError is False, set_result.structuredContent
    assert capability.active_model_id is None
    assert capability.activation.target_id == deployment.id
    assert set_result.structuredContent["activation"]["kind"] == "model_activation"

    clear_result = _call(
        "set_active_model", {"capability": str(capability.id), "deployment": None}, context
    )
    capability.refresh_from_db()
    assert clear_result.isError is False, clear_result.structuredContent
    assert clear_result.structuredContent["cleared"] is True
    assert capability.active_model_id is None


def test_benchmark_tool_and_capability_resource_preserve_serving():
    context = _context(permission=["read", "write", "train"])
    capability, train, _, _ = training_setup(context)
    job = FinetuningJob.objects.create(
        project=context.project, capability=capability, dataset=train, base_model="Qwen/Qwen3-8B"
    )
    benchmark = DeployedModel.objects.create(
        project=context.project, finetuning_job=job, model_id="ft-benchmark", status="ready"
    )
    live = DeployedModel.objects.create(project=context.project, model_id="ft-live", status="ready")
    capability.active_model = live
    capability.save(update_fields=["active_model"])
    result = _call(
        "set_benchmark_model",
        {"capability": str(capability.id), "deployment": str(benchmark.id)},
        context,
    )
    assert not result.isError, result.structuredContent
    assert result.structuredContent["source"] == "trained"
    assert result.structuredContent["model_id"] == benchmark.model_id
    capability.refresh_from_db()
    assert capability.benchmark_model_id == benchmark.id
    assert capability.active_model_id == live.id

    async def resource():
        with bind_context(context):
            contents = list(await read_resource(f"overmind://capabilities/{capability.id}"))
        return json.loads(contents[0].content)

    state = async_to_sync(resource)()
    assert state["benchmark_model"]["id"] == str(benchmark.id)
    assert [candidate["id"] for candidate in state["benchmark_candidates"]] == [str(benchmark.id)]
    result = _call("set_benchmark_model", {"capability": str(capability.id)}, context)
    assert not result.isError, result.structuredContent
    assert result.structuredContent["source"] == "codebase"
    assert result.structuredContent["model_id"] == capability.model
    capability.refresh_from_db()
    assert capability.benchmark_model_id is None
    assert capability.active_model_id == live.id


def test_benchmark_tool_rejects_infrastructure_and_foreign_projects():
    context = _context(permission=["read", "write", "train"])
    capability, _, _, _ = training_setup(context)
    foreign_context = _context()
    for project in (context.project, foreign_context.project):
        deployment = DeployedModel.objects.create(
            project=project, model_id=f"base-{project.id}", status="ready"
        )
        result = _call(
            "set_benchmark_model",
            {"capability": str(capability.id), "deployment": str(deployment.id)},
            context,
        )
        assert result.isError
    capability.refresh_from_db()
    assert capability.benchmark_model_id is None


@pytest.mark.covers("privacy")
def test_run_inference_redacts_service_errors(monkeypatch):
    context = _context(permission=["read", "write"])
    deployment = DeployedModel.objects.create(
        project=context.project,
        model_id="ft-infer",
        status=DeployedModel.Status.READY,
    )
    monkeypatch.setattr("overbae.api.credit_gate.require_credits", lambda _user: None)

    def fail(*args, **kwargs):
        raise RuntimeError("provider secret body")

    monkeypatch.setattr("overbae.services.inference_requests.submit", fail)
    result = _call(
        "run_inference",
        {
            "deployment": str(deployment.id),
            "request_key": "redaction-test",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "hello"}],
        },
        context,
    )
    assert result.isError is True
    assert result.structuredContent["error"]["code"] == "internal_error"
    assert "provider secret" not in str(result.structuredContent)


@pytest.mark.covers("privacy")
def test_start_rejects_credential_shaped_hyperparameter_keys():
    context = _context(permission=["read", "write"])
    capability, train, _, _ = training_setup(context)
    result = _call(
        "start_finetune",
        {
            "dataset": str(train.id),
            "capability": str(capability.id),
            "base_model": "Qwen/Qwen2.5-7B-Instruct",
            "hyperparameters": {"provider_api_key": "not accepted"},
        },
        context,
    )
    assert result.isError is True
    assert result.structuredContent["error"]["code"] == "invalid_input"
    assert not FinetuningJob.objects.filter(project=context.project).exists()


def test_model_swap_prompt_reports_why_it_is_unavailable(monkeypatch):
    context = _context(permission=["read", "write"])
    capability, train, _, _ = training_setup(context)
    job = FinetuningJob.objects.create(
        project=context.project,
        capability=capability,
        dataset=train,
        base_model="Qwen/Qwen2.5-7B-Instruct",
        status=FinetuningJob.Status.RUNNING,
    )
    monkeypatch.setattr(
        "overbae.services.model_swap_prompt.model_swap_prompt_for_job",
        lambda _job, pin=False, base_url="": (
            None,
            "Only successfully trained models can be shipped.",
        ),
    )
    result = _call("get_model_swap_prompt", {"finetune": str(job.id)}, context)
    assert result.isError is True
    assert result.structuredContent["error"]["code"] == "model_swap_prompt_not_ready"


def test_activation_receipt_can_be_polled_and_is_project_scoped():
    context = _context(permission=["read", "write"])
    capability, _, _, _ = training_setup(context)
    deployment = DeployedModel.objects.create(
        project=context.project, model_id="ft-receipt", status="ready"
    )
    result = _call(
        "set_active_model",
        {"capability": str(capability.pk), "deployment": str(deployment.pk)},
        context,
    )
    receipt = result.structuredContent["activation"]
    result = _call("get_job", {"kind": "model_activation", "id": receipt["id"]}, context)
    assert not result.isError, result.structuredContent
    assert result.structuredContent["status"] == "checking"
    other = _context(permission=["read", "write"])
    result = _call("get_job", {"kind": "model_activation", "id": receipt["id"]}, other)
    assert result.isError
    assert result.structuredContent["error"]["code"] == "resource_not_found"


def test_native_readiness_uses_explicit_full_cell_and_external_validation_without_product_evals(
    settings,
):
    settings.FINETUNING_BACKEND = "modal"
    context = _context()
    _, _, unrelated_eval, _ = training_setup(context)

    def decision(i):
        return {
            "decision": {
                "state": str(i),
                "question": "Choose",
                "kind": "choice",
                "options": ["A", "B"],
                "target_probabilities": [0.2, 0.8],
            }
        }

    train = frozen_dataset(context.project, [decision(i) for i in range(12)], contract="train")
    validation = frozen_dataset(
        context.project, [decision(i + 100) for i in range(3)], contract="train"
    )
    result = _call(
        "check_finetune_readiness",
        {
            "dataset": str(train.id),
            "cell": str(train.active_cell.id),
            "validation_dataset": str(validation.id),
            "validation_cell": str(validation.active_cell.id),
            "validation_enabled": True,
            "eval_model_before": False,
            "eval_model_after": False,
        },
        context,
    )
    assert not result.isError, result.structuredContent
    body = result.structuredContent
    assert body["eval_dataset"] is None
    assert body["dataset"]["validation"]["stats"]["train_examples"] == 12
    assert body["dataset"]["validation"]["stats"]["val_examples"] == 3
    assert body["training_contract"]["inference_contract"] == "decision"
    assert body["task_type"] == "unknown"
    assert body["task_type_source"] == "unknown"
    assert body["recommendations"] == []
    assert "Qwen/Qwen3-0.6B" in {model for tier in body["catalog"].values() for model in tier}
    assert "google/gemma-4-31B-it" not in {
        model for tier in body["catalog"].values() for model in tier
    }
    assert body["selection"]["validation_cell"] == str(validation.active_cell.id)
    assert str(unrelated_eval.id) not in json.dumps(body["selection"])


@pytest.mark.covers("work-once")
def test_repeated_launch_key_returns_one_job_and_rejects_changed_recipe(monkeypatch):
    context = _context(permission=["read", "write"])
    _, train, _, _ = training_setup(context)
    dispatch = Mock(return_value=SimpleNamespace(id="one-dispatch"))
    monkeypatch.setattr("overbae.tasks.finetuning.run_finetuning.apply_async", dispatch)
    monkeypatch.setattr("overbae.api.credit_gate.require_credits", lambda _: None)
    arguments = {
        "dataset": str(train.id),
        "cell": str(train.active_cell.id),
        "base_model": "Qwen/Qwen3.5-9B",
        "request_key": "one-experiment",
        "hyperparameters": {"training_type": {"type": "Lora"}, "seed": 17},
        "eval_model_before": False,
        "eval_model_after": False,
    }
    first = _call("start_finetune", arguments, context)
    second = _call("start_finetune", arguments, context)
    assert not first.isError and not second.isError, (
        first.structuredContent,
        second.structuredContent,
    )
    assert first.structuredContent["job"]["id"] == second.structuredContent["job"]["id"]
    assert dispatch.call_count == 1
    assert FinetuningJob.objects.filter(project=context.project).count() == 1
    changed = _call("start_finetune", {**arguments, "hyperparameters": {"seed": 18}}, context)
    assert changed.isError
    assert dispatch.call_count == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
def test_mcp_training_launch_dispatches_after_commit(monkeypatch):
    context = _context(permission=["read", "write"])
    _, train, _, _ = training_setup(context)
    dispatch = Mock(return_value=SimpleNamespace(id="committed-mcp-task"))
    monkeypatch.setattr("overbae.tasks.finetuning.run_finetuning.apply_async", dispatch)

    with transaction.atomic():
        job = launch_finetune(
            user=context.user,
            admit_new_training=lambda: None,
            project=context.project,
            dataset=train,
            capability=None,
            eval_dataset=None,
            eval_set=None,
            base_model="Qwen/Qwen3.5-9B",
            hyperparameters={"training_type": {"type": "Lora"}},
            name="Committed MCP launch",
            use_case="",
            validation_enabled=False,
            validation_split_ratio=0.2,
            validation_dataset=None,
            split_method="random",
            group_id=str(uuid.uuid4()),
            request_key="committed-mcp-launch",
            eval_model_before=False,
            eval_model_after=False,
        )
        dispatch.assert_not_called()

    job.refresh_from_db()
    dispatch.assert_called_once_with(kwargs={"job_id": str(job.pk)})
    assert job.celery_task_id == "committed-mcp-task"


def test_unsupported_gradient_accumulation_is_rejected_before_dispatch(settings, monkeypatch):
    settings.FINETUNING_BACKEND = "modal"
    context = _context(permission=["read", "write"])
    _, train, _, _ = training_setup(context)
    dispatch = Mock(return_value=SimpleNamespace(id="not-permitted-dispatch"))
    monkeypatch.setattr("overbae.tasks.finetuning.run_finetuning.apply_async", dispatch)
    monkeypatch.setattr("overbae.api.credit_gate.require_credits", lambda _: None)
    result = _call(
        "start_finetune",
        {
            "dataset": str(train.id),
            "base_model": "Qwen/Qwen3-0.6B",
            "request_key": "unsupported-accumulation",
            "hyperparameters": {"batch_size": 2, "gradient_accumulation_steps": 8},
            "eval_model_before": False,
            "eval_model_after": False,
        },
        context,
    )
    assert result.isError, result.structuredContent
    assert "batch_size" in json.dumps(result.structuredContent)
    assert not FinetuningJob.objects.filter(project=context.project).exists()
    dispatch.assert_not_called()
    estimate = _call(
        "estimate_finetune",
        {
            "dataset": str(train.id),
            "base_model": "Qwen/Qwen3-0.6B",
            "hyperparameters": {"batch_size": 2, "gradient_accumulation_steps": 8},
            "eval_model_before": False,
            "eval_model_after": False,
        },
        context,
    )
    assert estimate.isError
    assert "batch_size" in estimate.structuredContent["error"]["message"]


def test_native_evaluation_is_shared_by_mcp_rest_and_scoped_resources(settings):
    from overbae.services.native_evaluation import schedule

    settings.STRIPE_SECRET_KEY = ""
    context = _context(permission=["read", "write", "train"])
    train = frozen_dataset(context.project, TRAIN_ROWS, contract="train")
    job = FinetuningJob.objects.create(
        project=context.project,
        dataset=train,
        cell=train.active_cell,
        base_model="fixture",
        hyperparameters={"objective": "decision_cross_entropy"},
    )
    cells = []
    for role in ("calibration", "final"):
        dataset = frozen_dataset(
            context.project,
            [
                {
                    "input": {
                        "decision": {
                            "kind": "choice",
                            "state": role,
                            "question": "Choose",
                            "options": ["a", "b"],
                        }
                    },
                    "expected_output": {"probabilities": [1, 0]},
                }
            ],
            contract="eval",
        )
        cells.append(dataset.active_cell)
    arguments = {
        "job": str(job.id),
        "calibration_cell": str(cells[0].id),
        "final_cell": str(cells[1].id),
    }
    first = _call("schedule_native_evaluation", arguments, context)
    assert not first.isError, first.structuredContent
    plan = schedule(job, calibration_cell=cells[0], final_cell=cells[1])
    assert first.structuredContent["plan"]["id"] == str(plan.id)
    receipt = _call("get_job", {"kind": "native_evaluation", "id": str(plan.id)}, context)
    assert not receipt.isError, receipt.structuredContent
    other = _context(permission=["read", "write", "train"])
    assert _call("get_job", {"kind": "native_evaluation", "id": str(plan.id)}, other).isError
    assert _call("schedule_native_evaluation", arguments, other).isError


@pytest.mark.parametrize("baseline", ["false", 0, None, {}, []])
def test_native_baseline_rejects_non_boolean_choices(baseline, settings, monkeypatch):
    settings.FINETUNING_BACKEND = "modal"
    context = _context(permission=["read", "write"])
    train = frozen_dataset(
        context.project,
        [
            {
                "decision": {
                    "state": "state",
                    "question": "Choose",
                    "kind": "choice",
                    "options": ["A", "B"],
                    "target_probabilities": [1, 0],
                }
            }
        ],
        contract="train",
    )
    monkeypatch.setattr("overbae.api.credit_gate.require_credits", lambda _: None)
    result = _call(
        "start_finetune",
        {
            "dataset": str(train.id),
            "base_model": "Qwen/Qwen3.5-4B",
            "hyperparameters": {"pre_training_baseline": baseline},
        },
        context,
    )
    assert result.isError
    assert "pre_training_baseline" in json.dumps(result.structuredContent)
    assert not FinetuningJob.objects.filter(project=context.project).exists()
