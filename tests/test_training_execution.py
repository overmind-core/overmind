from copy import deepcopy

import pytest
from django.utils import timezone
from test_context_graph import lineage

from overbae.core.errors import InputValidationError
from overbae.services import context_graph, training_execution

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def execution_setup(*, runtime=None):
    project, _, _, cell, job, _ = lineage()
    job.status = "queued"
    job.save(update_fields=["status"])
    context_graph.refresh(project)
    context = context_graph.capture(
        project, roots=[f"training_run:{job.pk}"], purpose="training", request_key="run-context"
    )
    program = training_execution.retain_program(
        project,
        context=context,
        files={"train.py": "print('fixture')\n"},
        manifest={
            "entrypoint": "train.py",
            "runtime": runtime or {"release": "fixture"},
            "objective": "sft",
            "controls": ["stop", "checkpoint", "evaluate", "set_learning_rate", "set_clip_norm"],
        },
    )
    configuration = {"learning_rate": 0.0001, "max_grad_norm": 1.0}
    arguments = {
        "program": program,
        "context": context,
        "request_key": "run",
        "configuration": configuration,
        "limits": {
            "max_seconds": 3600,
            "max_cost_usd": 10,
            "max_reviews": 10,
            "max_interventions": 4,
            "learning_rate": [0.00001, 0.001],
            "clip_norm": [0.1, 2],
        },
        "qualification": {
            "state": "passed",
            "evidence": {"fixture": "cpu"},
            "identity": {
                "program": program.fingerprint,
                "runtime": program.manifest["runtime"]["release"],
                "configuration": context_graph.fingerprint(configuration),
                "data": cell.fingerprint,
            },
        },
    }
    job.hyperparameters = {"execution_limits": arguments["limits"]}
    job.save(update_fields=["hyperparameters"])
    return job, arguments


def event(sequence, kind, payload, step=0):
    return {
        "sequence": sequence,
        "kind": kind,
        "payload": payload,
        "step": step,
        "observed_at": timezone.now().isoformat(),
    }


def running():
    job, arguments = execution_setup()
    execution = training_execution.begin(job, **arguments)
    return training_execution.observe(
        execution, generation=1, events=[event(1, "state", {"state": "running"})]
    )


def request(execution, operation="set_learning_rate", arguments=None, request_key="adjust"):
    return training_execution.request_control(
        execution,
        operation=operation,
        arguments=arguments if arguments is not None else {"value": 0.00005},
        request_key=request_key,
        expected_revision=execution.revision,
        origin="agent",
        reason="Development loss worsened across comparable checks",
    )


@pytest.mark.parametrize("origin", ["agent", "user", "guard"])
@pytest.mark.parametrize("source", ["configuration", "checkpoint"])
def test_finalization_blocks_agent_controls_but_keeps_user_and_resource_stops(origin, source):
    execution = running()
    execution.configuration["max_steps"] = 20 if source == "configuration" else -1
    execution.save(update_fields=["configuration"])
    if source == "checkpoint":
        payload = {
            "path": "workspace/recovery/checkpoint-20",
            "program": execution.program.fingerprint,
            "data": execution.job.cell.fingerprint,
            "configuration": execution.configuration,
            "revision": 0,
            "step": 20,
            "total_steps": 20,
            "manifest": {
                "files": {
                    name: {"bytes": 1, "sha256": "a" * 64}
                    for name in [
                        "optimizer.pt",
                        "scheduler.pt",
                        "trainer_state.json",
                        "rng_state.pth",
                    ]
                }
            },
        }
    else:
        payload = {"loss": 1.0}
    training_execution.observe(
        execution,
        generation=1,
        events=[event(2, "checkpoint" if source == "checkpoint" else "metrics", payload, step=20)],
    )
    arguments = dict(
        request_key="finish",
        expected_revision=0,
        operation="stop",
        arguments={},
        origin=origin,
        reason="Stop",
    )
    if origin == "agent":
        with pytest.raises(InputValidationError, match="Optimizer steps have finished"):
            training_execution.request_control(execution, **arguments)
        assert not execution.controls.exists()
    else:
        assert training_execution.request_control(execution, **arguments).state == "requested"


def test_retries_reuse_execution_and_never_create_another_while_provider_outcome_is_unknown():
    job, arguments = execution_setup()
    execution = training_execution.begin(job, **arguments)
    assert training_execution.begin(job, **arguments).pk == execution.pk
    execution.state = "submission_unknown"
    execution.save(update_fields=["state"])
    with pytest.raises(InputValidationError):
        training_execution.begin(job, **{**arguments, "request_key": "retry"})
    with pytest.raises(InputValidationError):
        training_execution.begin(job, **{**arguments, "configuration": {"learning_rate": 0.1}})
    assert job.executions.count() == 1


def test_control_is_only_effective_after_a_matching_optimizer_boundary_receipt():
    execution = running()
    control = request(execution)
    assert request(execution).pk == control.pk
    execution.refresh_from_db()
    assert execution.configuration["learning_rate"] == 0.0001
    receipt = event(
        2,
        "command",
        {
            "id": str(control.pk),
            "fingerprint": control.fingerprint,
            "generation": 1,
            "state": "applied",
            "revision": 1,
            "configuration": {"learning_rate": 0.00005, "max_grad_norm": 1.0},
            "at_optimizer_boundary": True,
        },
        step=10,
    )
    invalid = deepcopy(receipt)
    invalid["payload"]["at_optimizer_boundary"] = False
    with pytest.raises(InputValidationError):
        training_execution.observe(execution, generation=1, events=[invalid])
    applied = training_execution.observe(execution, generation=1, events=[receipt])
    assert applied.configuration["learning_rate"] == 0.00005
    assert applied.revision == 1
    control.refresh_from_db()
    assert control.state == "applied" and not control.verification
    assert (
        training_execution.observe(execution, generation=1, events=[receipt]).observed_sequence == 2
    )


def test_user_stop_supersedes_agent_changes_and_waits_for_observed_exit():
    execution = running()
    control = request(execution)
    stop = training_execution.request_control(
        execution,
        request_key="user-stop",
        expected_revision=0,
        operation="stop",
        arguments={},
        origin="user",
        reason="User stopped the run",
    )
    execution.refresh_from_db()
    control.refresh_from_db()
    assert execution.state == "stopping" and execution.completed_at is None
    assert control.state == "superseded"
    assert [item["id"] for item in training_execution.pending_controls(execution)] == [str(stop.pk)]
    with pytest.raises(InputValidationError):
        request(execution, request_key="late-adjustment")
    finished = training_execution.observe(
        execution, generation=1, events=[event(2, "state", {"state": "stopped"}, step=10)]
    )
    assert finished.state == "stopped" and finished.completed_at is not None


def test_out_of_order_events_and_changed_replays_roll_back_the_batch():
    execution = running()
    sample = event(2, "metrics", {"loss": 1.2, "accuracy": None}, step=3)
    with pytest.raises(InputValidationError):
        training_execution.observe(
            execution, generation=1, events=[sample, event(4, "metrics", {"loss": 1.0}, step=4)]
        )
    assert execution.observations.count() == 1
    training_execution.observe(execution, generation=1, events=[sample])
    with pytest.raises(InputValidationError):
        training_execution.observe(
            execution, generation=1, events=[{**sample, "payload": {"loss": 0.5}}]
        )
    with pytest.raises(InputValidationError):
        training_execution.observe(execution, generation=2, events=[sample])
    with pytest.raises(InputValidationError, match="Checkpoint"):
        training_execution.observe(
            execution,
            generation=1,
            events=[
                event(
                    3,
                    "checkpoint",
                    {
                        "manifest": {"files": {"optimizer.pt": {"bytes": 1, "sha256": "a" * 64}}},
                        "path": "workspace/recovery/checkpoint",
                        "total_steps": 30,
                    },
                    step=None,
                )
            ],
        )


def test_measured_cost_guard_stops_without_treating_unreported_cost_as_zero():
    execution = running()
    assert execution.cost_usd is None
    observed = training_execution.observe(
        execution, generation=1, events=[event(2, "usage", {"cost_usd": 10.1})]
    )
    assert observed.state == "stopping"
    assert observed.controls.get().origin == "guard"
    with pytest.raises(InputValidationError):
        training_execution.observe(
            execution, generation=1, events=[event(3, "usage", {"cost_usd": 9.0})]
        )


def test_changed_program_or_training_data_requires_fresh_qualification():
    job, arguments = execution_setup()
    job.cell.fingerprint = "b" * 64
    job.cell.save(update_fields=["fingerprint"])
    with pytest.raises(InputValidationError):
        training_execution.begin(job, **arguments)
    assert not job.executions.exists()


@pytest.mark.covers("data-logic")
def test_demo_training_context_is_terminal_and_reset_clears_protected_records():
    from overbae.management.commands.seed_demo import reset_training_agent_demo, seed_training_agent
    from overbae.models import ContextSnapshot, TrainingProgram

    job, _ = execution_setup()
    job.status = "succeeded"
    job.completed_at = timezone.now()
    job.save(update_fields=["status", "completed_at"])
    seed_training_agent(job)
    episode = job.agent_runs.get()
    assert episode.state == "completed" and episode.result["synthetic"]
    assert not job.executions.exists()
    assert episode.context.manifest["nodes"]
    project = job.project
    reset_training_agent_demo([project.slug])
    assert not job.agent_runs.exists()
    assert not ContextSnapshot.objects.filter(project=project).exists()
    assert not TrainingProgram.objects.filter(project=project).exists()
    job.delete()


def test_recovery_requires_matching_full_state_and_a_real_restored_optimizer_step():
    execution = running()
    files = {
        name: {"bytes": 1, "sha256": "a" * 64}
        for name in (
            "optimizer.pt",
            "scheduler.pt",
            "trainer_state.json",
            "rng_state.pth",
            "model.safetensors",
        )
    }
    receipt = {
        "path": "workspace/recovery/checkpoint-10",
        "program": execution.program.fingerprint,
        "data": execution.job.cell.fingerprint,
        "configuration": execution.configuration,
        "revision": 0,
        "step": 10,
        "total_steps": 30,
        "manifest": {"files": files},
    }
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[event(2, "checkpoint", receipt, 10), event(3, "state", {"state": "failed"}, 11)],
    )
    checkpoint = execution.job.retained_checkpoints.get(verification__full_state_retained=True)
    args = {
        "program": execution.program,
        "context": execution.context,
        "request_key": "recover",
        "configuration": execution.configuration,
        "limits": execution.limits,
        "recovery_checkpoint": checkpoint,
    }
    with pytest.raises(InputValidationError, match="Recovery"):
        training_execution.begin(execution.job, **{**args, "configuration": {"learning_rate": 0.5}})
    successor = training_execution.begin(execution.job, **args)
    proof = {
        "identity": successor.qualification["identity"],
        "state": "passed",
        "evidence": {
            "optimizer": {
                "checkpoint": receipt["manifest"],
                "optimizer_verified": True,
                "scheduler_verified": True,
                "restored_step": 10,
                "optimizer_steps": 10,
            }
        },
    }
    with pytest.raises(InputValidationError, match="advance"):
        training_execution.observe(
            successor, generation=2, events=[event(1, "qualification", proof)]
        )
    proof["evidence"]["optimizer"]["optimizer_steps"] = 11
    training_execution.observe(successor, generation=2, events=[event(1, "qualification", proof)])
    checkpoint.refresh_from_db()
    assert checkpoint.verification["resume_verified"]


@pytest.mark.covers("mcp-surface")
def test_training_controls_are_scoped_and_expose_requests_separately_from_acknowledgements():
    from mcp_fixtures import call_tool
    from rest_framework.test import APIClient

    from overbae.models import APIToken, Project, ProjectMembership, User
    from overbae.services.mcp.context import MCPContext

    execution = running()
    user = User.objects.create_user(email="controller@example.test")
    foreign = User.objects.create_user(email="foreign-controller@example.test")
    other = Project.objects.create(name="Other", slug="other-controller")
    ProjectMembership.objects.create(user=user, project=execution.job.project)
    ProjectMembership.objects.create(user=foreign, project=other)
    client = APIClient()
    client.force_authenticate(user=foreign)
    assert client.get(f"/api/training-executions/{execution.pk}/").status_code == 404
    readonly = MCPContext(
        user=user,
        project=execution.job.project,
        token=APIToken(scope={"scope": "project", "permission": ["read"]}),
    )
    payload = {
        "execution": str(execution.pk),
        "request_key": "checkpoint",
        "expected_revision": 0,
        "operation": "checkpoint",
        "arguments": {},
        "reason": "Keep a recovery point",
    }
    assert call_tool("control_training_execution", payload, readonly).isError
    client.force_authenticate(user=user)
    body = {key: value for key, value in payload.items() if key != "execution"}
    response = client.post(f"/api/training-executions/{execution.pk}/control/", body, format="json")
    assert response.status_code == 200, response.data
    assert response.data["state"] == "requested" and response.data["receipt"] == {}
    assert (
        client.post(f"/api/training-executions/{execution.pk}/control/", body, format="json").data[
            "id"
        ]
        == response.data["id"]
    )


@pytest.mark.parametrize("with_generation", [False, True])
def test_verification_window_counts_checks_not_each_metric_stream(with_generation):
    execution = running()
    execution.configuration.update(max_steps=600, monitoring={"mode": "adaptive", "max_checks": 8})
    execution.save(update_fields=["configuration"])
    observations = []
    for step in [50, 100, 150, 200]:
        streams = ["eval_loss", "generation/accuracy"] if with_generation else ["eval_loss"]
        for metric in streams:
            observations.append(
                event(
                    len(observations) + 2,
                    "validation",
                    {
                        "sample_fingerprint": ("a" if metric == "eval_loss" else "b") * 64,
                        "configuration_revision": 0,
                        "metrics": {metric: 0.8},
                        "coverage": {"expected": 10, "evaluated": 10, "complete": True},
                    },
                    step=step,
                )
            )
    training_execution.observe(execution, generation=1, events=observations)
    assert training_execution.verification_window(execution, 200) == 3
