import json
from datetime import timedelta

import modal
import pytest
from django.utils import timezone
from test_training_execution import event, execution_setup

from overbae.core.errors import InputValidationError
from overbae.models import TrainingCampaign, TrainingTrial, User
from overbae.services import training_execution, training_provider
from overbae.services.context_graph import fingerprint
from overbae.tasks.finetuning import observe_finetuning_job

pytestmark = [pytest.mark.django_db, pytest.mark.covers("work-once")]


@pytest.mark.covers("ledger")
def test_training_lease_rejects_budget_that_only_covers_function_rates():
    with pytest.raises(InputValidationError, match="one-minute compute lease"):
        training_provider.compute_allowance(
            {"max_seconds": 900, "max_cost_usd": 0.12}, gpu_type="H100", gpu_count=1
        )


@pytest.mark.covers("ledger")
def test_uncapped_compute_keeps_its_deadline_and_estimated_cost_rate():
    quoted = training_provider.compute_allowance(
        {"max_seconds": 900, "max_cost_usd": None}, gpu_type="H100", gpu_count=1
    )
    assert quoted["seconds"] == 900
    assert quoted["compute_usd_per_second"] > 0


def test_uncapped_execution_recovery_consumes_remaining_runtime(fake_modal):
    execution, package = staged(fake_modal, uncapped=True)
    training_provider.launch(execution, package)
    execution.refresh_from_db()
    quote = training_provider.recovery_allowance(execution)
    assert quote["max_cost_usd"] is None
    assert 60 <= quote["max_seconds"] < execution.limits["max_seconds"]
    assert quote["can_start"]
    assert (
        training_provider.remaining_allowance(execution.job, exclude=execution.pk)["max_cost_usd"]
        is None
    )


def test_diagnostic_inspection_reads_only_bounded_retained_execution_output(fake_modal):
    execution, package = staged(fake_modal)
    execution.submission = {**package, "exit_confirmed_at": timezone.now().isoformat()}
    content = b'{"finite":true,"gradient_norm":0.75}\n'
    path = "workspace/finite-gradient-evidence.jsonl"
    fake_modal.files[f"{package['volume']}:{path}"] = content
    first = training_provider.inspect_artifact(execution, path=path, limit=8)
    assert first["content"].encode() == content[:8]
    assert first["next_offset_bytes"] == 8
    rest = training_provider.inspect_artifact(execution, path=path, offset=8)
    assert first["content"] + rest["content"] == content.decode()
    assert rest["next_offset_bytes"] is None
    with pytest.raises(InputValidationError, match="did not retain"):
        training_provider.inspect_artifact(execution, path="workspace/missing.json")
    execution.submission.pop("exit_confirmed_at")
    with pytest.raises(InputValidationError, match="confirmed provider exit"):
        training_provider.inspect_artifact(execution, path=path)


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "workspace/../../secret.json", "execution.json", "workspace/a.pt"]
)
def test_diagnostic_inspection_cannot_read_host_paths_or_weights(fake_modal, path):
    execution, _ = staged(fake_modal)
    with pytest.raises(InputValidationError, match="bounded text diagnostic"):
        training_provider.inspect_artifact(execution, path=path)


def test_publication_resumes_the_saved_call_after_timeout_without_duplicate_dispatch(fake_modal):
    execution, _ = staged(fake_modal)
    artifact = {"files": {"weights": {"bytes": 1, "sha256": "a" * 64}}}
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                1,
                "state",
                {
                    "state": "succeeded",
                    "artifact": artifact,
                    "identity": fingerprint(artifact),
                },
            )
        ],
    )
    execution.submission = {"run_id": "ft-fixture", "volume": "fixture-volume"}
    execution.save(update_fields=["submission"])
    fake_modal.deploy(
        "fixture-training",
        "publish_native_training",
        lambda **kw: {"execution_artifact": kw["identity"]},
        held=True,
    )
    assert training_provider.publish(execution) is None
    execution.refresh_from_db()
    call_id = execution.submission["publication"]["call_id"]
    assert training_provider.publish(execution) is None
    assert fake_modal.spawns().count("publish_native_training") == 1
    fake_modal.calls[call_id].run()
    execution.submission["publication"]["started_at"] = (
        timezone.now() - timedelta(hours=1)
    ).isoformat()
    execution.save(update_fields=["submission"])
    receipt = training_provider.publish(execution)
    assert receipt["execution_artifact"] == fingerprint(artifact)
    assert training_provider.publish(execution) == receipt
    assert fake_modal.spawns().count("publish_native_training") == 1


def test_unsuccessful_execution_cannot_leave_a_publication_intent(fake_modal):
    execution, _ = staged(fake_modal)
    with pytest.raises(InputValidationError, match="confirmed successful"):
        training_provider.publish(execution)
    execution.refresh_from_db()
    assert "publication" not in execution.submission
    assert "publish_native_training" not in fake_modal.spawns()


def test_publication_deadline_terminates_the_saved_call_without_restarting(fake_modal):
    execution, _ = staged(fake_modal)
    artifact = {"files": {"weights": {"bytes": 1, "sha256": "a" * 64}}}
    execution = training_execution.observe(
        execution,
        generation=1,
        events=[
            event(
                1,
                "state",
                {"state": "succeeded", "artifact": artifact, "identity": fingerprint(artifact)},
            )
        ],
    )
    execution.submission = {"run_id": "ft-fixture", "volume": "fixture-volume"}
    execution.save(update_fields=["submission"])
    fake_modal.deploy("fixture-training", "publish_native_training", lambda **kw: {}, held=True)
    assert training_provider.publish(execution) is None
    execution.refresh_from_db()
    publication = execution.submission["publication"]
    publication["started_at"] = (timezone.now() - timedelta(hours=1)).isoformat()
    execution.save(update_fields=["submission"])
    for _ in range(2):
        with pytest.raises(InputValidationError, match="deadline"):
            training_provider.publish(execution)
    assert fake_modal.cancelled == [(publication["call_id"], {"terminate_containers": True})]
    assert fake_modal.spawns().count("publish_native_training") == 1


def staged(fake_modal, *, source_release=False, uncapped=False):
    job, arguments = execution_setup()
    if uncapped:
        arguments["limits"]["max_cost_usd"] = None
    job.hyperparameters = {"execution_limits": arguments["limits"]}
    job.save(update_fields=["hyperparameters"])
    program = arguments["program"]
    program.manifest["runtime"].update(app="fixture-training", environment="fixture")
    if source_release:
        from pathlib import Path

        from modal_shared.training_release import identity

        release = identity(Path(__file__).resolve().parents[1])["release"]
        program.manifest["runtime"]["release"] = release
        arguments["qualification"]["identity"]["runtime"] = release
    program.manifest["parameters"] = {}
    program.save(update_fields=["manifest"])
    execution = training_execution.begin(job, **arguments)
    from modal_shared.stacks import train_function_name

    fake_modal.deploy("fixture-training", train_function_name("default"), lambda: None)
    package = training_provider.stage(
        execution,
        run_id="ft-fixture",
        engine_environment={
            "UNSLOTH_IMAGE": "default",
            "BASE_MODEL_PATH": "/weights/.base_models/fixture",
            "LEARNING_RATE": "0.0001",
        },
        gpu_type="H100",
        gpu_count=1,
    )
    return execution, package


def test_unknown_sandbox_ack_reconciles_by_saved_identity_without_resubmitting(fake_modal):
    execution, package = staged(fake_modal)
    fake_modal.sandbox_create_error = TimeoutError("lost acknowledgement")
    with pytest.raises(TimeoutError):
        training_provider.launch(execution, package)
    execution.refresh_from_db()
    assert execution.state == "submission_unknown"
    with pytest.raises(InputValidationError):
        training_provider.launch(execution, package)
    recovered = training_provider.reconcile(execution)
    assert recovered.provider_id in fake_modal.sandboxes
    assert len(fake_modal.sandboxes) == 1
    sandbox = fake_modal.sandboxes[recovered.provider_id]
    assert sandbox.options["block_network"] and sandbox.options["secrets"] == []
    assert sandbox.options["volumes"]["/inputs"].read_only
    contract = json.loads(fake_modal.files[package["volume"] + ":execution.json"])
    mount = contract["base_model"]
    assert mount == "/weights/.base_models/fixture"
    assert sandbox.options["volumes"][mount].sub_path == ".base_models/fixture"
    assert sandbox.options["volumes"][mount].read_only


def test_provider_exit_drains_all_retained_pages_before_deciding_failure(fake_modal):
    execution, package = staged(fake_modal)
    identity = training_provider.launch(execution, package)
    fake_modal.sandboxes[identity].exit_code = 0
    events = [event(1, "state", {"state": "running"})]
    events.extend(event(i, "metrics", {"loss": 1.0 / i}) for i in range(2, 604))
    artifact = {"files": {"weights": {"bytes": 1, "sha256": "a" * 64}}}
    events.append(
        event(
            604,
            "state",
            {"state": "succeeded", "artifact": artifact, "identity": fingerprint(artifact)},
        )
    )
    fake_modal.files[package["volume"] + ":events.json"] = json.dumps(events).encode()
    execution.refresh_from_db()
    observed = training_provider.poll(execution)
    assert observed.state == "succeeded" and observed.observed_sequence == 604
    assert observed.submission["exit_confirmed_at"]
    repeated = training_provider.poll(observed)
    assert repeated.submission["exit_confirmed_at"] == observed.submission["exit_confirmed_at"]


def test_control_delivery_and_event_receipt_use_the_exact_sandbox_boundary(fake_modal, scripted):
    execution, package = staged(fake_modal)
    identity = training_provider.launch(execution, package)
    execution = training_execution.observe(
        execution, generation=1, events=[event(1, "state", {"state": "running"})]
    )
    control = training_execution.request_control(
        execution,
        request_key="stop",
        expected_revision=0,
        operation="stop",
        arguments={},
        origin="user",
        reason="Stop",
    )
    api = scripted(f"https://sandbox.test/{identity}")
    api.reply(
        json_body={"identity": execution.program.fingerprint, "process": {"state": "running"}}
    )
    api.reply(json_body={"generation": 1, "events": []})
    api.reply(json_body={"accepted": [str(control.pk)]})
    observed = training_provider.poll(execution)
    control.refresh_from_db()
    assert control.state == "requested"
    assert api.calls[2].json["commands"][0]["id"] == str(control.pk)
    api.reply(
        json_body={"identity": execution.program.fingerprint, "process": {"state": "running"}}
    )
    api.reply(
        json_body={
            "generation": 1,
            "events": [
                event(
                    2,
                    "command",
                    {
                        "id": str(control.pk),
                        "fingerprint": control.fingerprint,
                        "generation": 1,
                        "state": "applied",
                        "configuration": execution.configuration,
                        "revision": 1,
                        "at_optimizer_boundary": True,
                    },
                    step=10,
                )
            ],
        }
    )
    execution.refresh_from_db()
    observed = training_provider.poll(observed)
    assert observed.state == "stopping"
    assert fake_modal.sandboxes[identity].exit_code is None
    control.refresh_from_db()
    assert control.state == "applied"
    assert sum(bool(call.json and "commands" in call.json) for call in api.calls) == 1
    sandbox = fake_modal.sandboxes[identity]
    assert sandbox.options["block_network"] is True
    assert "authorization" not in api.calls[0].headers
    assert any(kind == "sandbox_exec" for kind, _, _, _ in fake_modal.log)
    repeated = training_execution.request_control(
        observed,
        request_key="stop",
        expected_revision=1,
        operation="stop",
        arguments={},
        origin="user",
        reason="Stop",
    )
    assert repeated.pk == control.pk
    control.created_at = timezone.now() - timedelta(seconds=31)
    control.save(update_fields=["created_at"])
    api.reply(
        json_body={"identity": execution.program.fingerprint, "process": {"state": "running"}}
    )
    api.reply(json_body={"generation": 1, "events": []})
    observed = training_provider.poll(observed)
    assert observed.state == "stopped"
    assert observed.submission["exit_confirmed_at"]
    assert training_provider.monitoring(observed) == {}


def test_provider_observes_completion_before_delivering_a_stale_agent_stop(fake_modal, scripted):
    execution, package = staged(fake_modal)
    identity = training_provider.launch(execution, package)
    execution.configuration["max_steps"] = 20
    execution.save(update_fields=["configuration"])
    execution = training_execution.observe(
        execution, generation=1, events=[event(1, "state", {"state": "running"})]
    )
    control = training_execution.request_control(
        execution,
        request_key="review",
        expected_revision=0,
        operation="stop",
        arguments={},
        origin="agent",
        reason="Development loss worsened",
    )
    api = scripted(f"https://sandbox.test/{identity}")
    api.reply(
        json_body={"identity": execution.program.fingerprint, "process": {"state": "running"}}
    )
    api.reply(json_body={"generation": 1, "events": [event(2, "metrics", {"loss": 1.4}, step=20)]})
    observed = training_provider.poll(execution)
    control.refresh_from_db()
    assert observed.state == "running"
    assert control.state == "superseded"
    assert fake_modal.sandboxes[identity].exit_code is None
    assert not any(call.json and "commands" in call.json for call in api.calls)


@pytest.mark.parametrize("checkpoint, qualified", [(False, False), (False, True), (True, True)])
def test_failed_execution_repairs_or_resumes_once_after_confirmed_exit(
    fake_modal, fake_llm, checkpoint, qualified
):
    from overbae.models import User
    from overbae.services import native_training, training_agent

    execution, package = staged(fake_modal, source_release=True)
    job = execution.job
    job.triggered_by = User.objects.create_user(email="recovery@example.test")
    job.requested_configuration = {"runtime": execution.program.manifest["runtime"]}
    job.save(update_fields=["triggered_by", "requested_configuration"])
    identity = training_provider.launch(execution, package)
    events = [event(1, "state", {"state": "running"})]
    if checkpoint:
        manifest = {
            "files": {
                name: {"bytes": 1, "sha256": "a" * 64}
                for name in (
                    "optimizer.pt",
                    "scheduler.pt",
                    "trainer_state.json",
                    "rng_state.pth",
                    "model.safetensors",
                )
            }
        }
        events.append(
            event(
                2,
                "checkpoint",
                {
                    "path": "workspace/recovery/checkpoint-10",
                    "program": execution.program.fingerprint,
                    "data": job.cell.fingerprint,
                    "configuration": execution.configuration,
                    "revision": 0,
                    "step": 10,
                    "total_steps": 30,
                    "manifest": manifest,
                },
                10,
            )
        )
    else:
        events = []
        execution.qualification = {
            **execution.qualification,
            "state": "passed" if qualified else "failed",
        }
        execution.save(update_fields=["qualification"])
    events.append(event(len(events) + 1, "state", {"state": "failed", "error": "Provider exited"}))
    execution = training_execution.observe(execution, generation=1, events=events)
    assert native_training.recover_execution(execution) == (None, False)
    fake_modal.files[package["volume"] + ":events.json"] = json.dumps(events).encode()
    fake_modal.files[package["volume"] + ":stdout.log"] = (
        b"ValueError: Monitoring selection conflicts"
    )
    fake_modal.sandboxes[identity].exit_code = 1
    execution = training_provider.poll(execution)
    assert native_training.recover_execution(execution) == (None, True)
    episode = job.agent_runs.get()
    reference = (
        f"checkpoint:{job.retained_checkpoints.get().pk}" if checkpoint else "qualification_failure"
    )
    response = {"rationale": "Use retained evidence", "evidence": [reference]}
    if checkpoint:
        response["action"] = "resume"
    else:
        response.update(
            files=[
                {
                    "path": "train.py",
                    "source": "from training_runtime.engine import train\ntrain()\n",
                }
            ],
            entrypoint="train.py",
            controls=["stop"],
            checks=["Run optimizer qualification"],
        )

    def decision(request):
        packet = json.loads(request.messages[-1]["content"])
        if checkpoint:
            assert packet["evidence"]["failure"]["runtime_result"]["error"] == "Provider exited"
        else:
            assert (
                "Monitoring selection conflicts"
                in packet["evidence"]["failure"]["runtime_log_tail"]
            )
            original = packet["evidence"]["original_program"]
            assert original["files"] == execution.program.files
            assert original["manifest"] == execution.program.manifest
            response["controls"] = original["manifest"]["controls"]
        return json.dumps(response)

    fake_llm.on(
        lambda request: (
            request.schema_name == ("RecoveryDecision" if checkpoint else "ProgramProposal")
        ),
        decision,
    )
    assert training_agent.run(episode).state == "completed"
    episode.refresh_from_db()
    episode.usage = {**episode.usage, "response_cost": 0.05}
    episode.save(update_fields=["usage"])
    fake_modal.files[package["volume"] + ":stdout.log"] += b"\nProvider cleanup complete"
    successor, waiting = native_training.recover_execution(execution)
    assert not waiting and successor.generation == 2
    assert (successor.recovery_checkpoint_id is not None) == checkpoint
    assert successor.qualification["state"] == "pending"
    assert native_training.recover_execution(execution)[0].pk == successor.pk
    assert len(fake_modal.sandboxes) == 2
    assert native_training.cancel(f"training:{execution.pk}") is None
    assert successor.submission["allowance"]["seconds"] <= package["allowance"]["seconds"]


@pytest.mark.parametrize("cancel", [False, True])
def test_agent_rolls_back_to_chosen_full_state_only_after_exit_and_user_cancel_wins(
    fake_modal, cancel
):
    from overbae.models import User
    from overbae.services import native_training, training_agent

    execution, package = staged(fake_modal)
    job = execution.job
    job.triggered_by = User.objects.create_user(email="rollback@example.test")
    job.save(update_fields=["triggered_by"])
    identity = training_provider.launch(execution, package)
    events = [event(1, "state", {"state": "running"})]
    for sequence, step in [(2, 10), (3, 20)]:
        events.append(
            event(
                sequence,
                "checkpoint",
                {
                    "path": f"checkpoints/{step}",
                    "retention": "immutable",
                    "program": execution.program.fingerprint,
                    "data": job.cell.fingerprint,
                    "configuration": execution.configuration,
                    "revision": 0,
                    "step": step,
                    "total_steps": 40,
                    "manifest": {
                        "files": {
                            name: {"bytes": 1, "sha256": "a" * 64}
                            for name in (
                                "optimizer.pt",
                                "scheduler.pt",
                                "trainer_state.json",
                                "rng_state.pth",
                                "model.safetensors",
                            )
                        }
                    },
                },
                step,
            )
        )
    execution = training_execution.observe(execution, generation=1, events=events)
    checkpoint = job.retained_checkpoints.get(step=10)
    reference = f"checkpoint:{checkpoint.pk}"
    episode = training_agent.claim(
        training_agent.enqueue(
            job,
            execution=execution,
            reason="review",
            request_key="rollback",
            evidence={reference: {"step": 10}},
        )
    )
    training_agent.accept(
        episode,
        training_agent.ReviewDecision(
            action="rollback",
            checkpoint=checkpoint.pk,
            value=None,
            rationale="Restore the measured state before a harmful configuration change",
            evidence=[reference],
            expected_effect="Recover the earlier development trajectory",
            verification_metric="eval_loss",
        ),
        {"response_cost": 0.01},
    )
    execution.refresh_from_db()
    assert native_training.recover_execution(execution) == (None, False)
    if cancel:
        native_training.cancel(f"training:{execution.pk}")
    events.append(event(4, "state", {"state": "stopped"}, 21))
    fake_modal.files[package["volume"] + ":events.json"] = json.dumps(events).encode()
    fake_modal.sandboxes[identity].exit_code = 0
    execution = training_provider.poll(execution)
    successor, waiting = native_training.recover_execution(execution)
    assert not waiting
    if cancel:
        assert successor is None and len(fake_modal.sandboxes) == 1
    else:
        assert successor.recovery_checkpoint_id == checkpoint.pk
        assert successor.qualification["state"] == "pending"
        assert native_training.recover_execution(execution)[0].pk == successor.pk
        assert len(fake_modal.sandboxes) == 2


def test_native_monitoring_reads_its_attempt_volume_and_retains_verified_examples(fake_modal):
    from test_training_monitoring_receipts import receipt

    from overbae.services import training_monitoring

    execution, package = staged(fake_modal)
    training_provider.launch(execution, package)
    execution.refresh_from_db()
    job = execution.job
    job.provider = "modal"
    job.remote_job_id = f"training:{execution.pk}"
    job.requested_configuration = {"runtime": execution.program.manifest["runtime"]}
    job.save(update_fields=["provider", "remote_job_id", "requested_configuration"])
    examples = [{"row": 1, "prediction": "yes", "reference": "yes"}]
    artifact = {"path": "examples.json", "sha256": fingerprint(examples)}
    fake_modal.files[package["volume"] + ":workspace/examples.json"] = json.dumps(
        {**artifact, "examples": examples}
    ).encode()
    result = training_monitoring.observe(
        job, {"checks": [receipt(artifact=artifact)]}, collect_examples=True
    )
    assert result["collection"]["state"] == "observed"
    check = job.validation_runs.get()
    assert training_monitoring.examples(job, str(check.pk), offset=0, limit=10)["items"] == examples


def test_exit_between_poll_and_bridge_read_uses_committed_journal(fake_modal):
    execution, package = staged(fake_modal)
    training_provider.launch(execution, package)
    fake_modal.sandbox_exit_on_exec = 0
    artifact = {"files": {"weights": {"bytes": 1, "sha256": "a" * 64}}}
    fake_modal.files[package["volume"] + ":events.json"] = json.dumps(
        [
            event(
                1,
                "state",
                {"state": "succeeded", "artifact": artifact, "identity": fingerprint(artifact)},
            )
        ]
    ).encode()
    execution.refresh_from_db()
    observed = training_provider.poll(execution)
    assert observed.state == "succeeded"
    assert observed.submission["exit_code"] == 0
    assert len(fake_modal.sandboxes) == 1


def test_shutting_down_provider_waits_for_exit_without_claiming_success(fake_modal):
    execution, package = staged(fake_modal)
    identity = training_provider.launch(execution, package)
    fake_modal.sandbox_exec_error = modal.exception.ConflictError("Modal Sandbox is shutting down.")
    execution.refresh_from_db()
    observed = training_provider.poll(execution)
    assert observed.state == "qualified"
    assert "exit_confirmed_at" not in observed.submission
    fake_modal.sandboxes[identity].exit_code = 0
    observed = training_provider.poll(observed)
    assert observed.state == "failed"
    assert observed.submission["exit_code"] == 0


@pytest.mark.parametrize("error", [modal.exception.ConflictError, modal.exception.NotFoundError])
def test_monitoring_waits_for_provider_shutdown_before_using_retained_measurements(
    fake_modal, error
):
    execution, package = staged(fake_modal)
    identity = training_provider.launch(execution, package)
    execution.refresh_from_db()
    fake_modal.sandbox_exec_error = error("Modal Sandbox is shutting down.")
    assert training_provider.monitoring(execution) == {}
    assert fake_modal.sandboxes[identity].exit_code is None
    assert "exit_confirmed_at" not in execution.submission


def test_chat_completion_keeps_the_published_checkpoint_for_campaign_selection(fake_modal):
    execution, package = staged(fake_modal)
    provider_id = training_provider.launch(execution, package)
    fake_modal.sandboxes[provider_id].exit_code = 0
    artifact = {"files": {"weights": {"bytes": 1, "sha256": "a" * 64}}}
    fake_modal.files[package["volume"] + ":events.json"] = json.dumps(
        [
            event(
                1,
                "state",
                {"state": "succeeded", "artifact": artifact, "identity": fingerprint(artifact)},
            )
        ]
    ).encode()
    fake_modal.files[package["volume"] + ":workspace/monitoring.json"] = json.dumps(
        {"selected_checkpoint": "1:0"}
    ).encode()
    execution.refresh_from_db()
    execution.submission["published_artifact"] = {
        "artifact_identity": "sealed-chat-identity",
        "execution_artifact": fingerprint(artifact),
    }
    execution.save(update_fields=["submission"])
    job = execution.job
    job.status = "running"
    job.remote_job_id = f"training:{execution.pk}"
    job.requested_configuration = {"runtime": execution.program.manifest["runtime"]}
    job.provider = "modal"
    job.save(update_fields=["status", "remote_job_id", "requested_configuration", "provider"])
    owner = User.objects.create_user(email="chat-checkpoint@example.test")
    campaign = TrainingCampaign.objects.create(
        project=job.project,
        created_by=owner,
        context=execution.context,
        request_key="chat-checkpoint",
        fingerprint="chat-checkpoint",
        specification={},
        runtime={},
        deadline=timezone.now() + timedelta(hours=1),
    )
    TrainingTrial.objects.create(
        campaign=campaign,
        job=job,
        request_key="trial",
        fingerprint="trial",
        proposal={},
        reservation_usd=1,
    )
    observe_finetuning_job(job)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert job.result["checkpoint_selection"] == "1:0"
    assert job.result["artifact_identity"] == "sealed-chat-identity"
    assert "inference_contract" not in job.result


def test_terminal_publication_timeout_fails_the_job_without_replaying_training(fake_modal):
    execution, package = staged(fake_modal)
    provider_id = training_provider.launch(execution, package)
    fake_modal.sandboxes[provider_id].exit_code = 0
    artifact = {"files": {"weights": {"bytes": 1, "sha256": "a" * 64}}}
    fake_modal.files[package["volume"] + ":events.json"] = json.dumps(
        [
            event(
                1,
                "state",
                {"state": "succeeded", "artifact": artifact, "identity": fingerprint(artifact)},
            )
        ]
    ).encode()

    def timed_out(**kwargs):
        raise modal.exception.FunctionTimeoutError("Publication input hit its timeout")

    fake_modal.deploy("fixture-training", "publish_native_training", timed_out)
    job = execution.job
    job.status = "running"
    job.remote_job_id = f"training:{execution.pk}"
    job.requested_configuration = {"runtime": execution.program.manifest["runtime"]}
    job.provider = "modal"
    job.save(update_fields=["status", "remote_job_id", "requested_configuration", "provider"])
    observe_finetuning_job(job)
    job.refresh_from_db()
    execution.refresh_from_db()
    assert job.status == "failed"
    assert "publication timed out" in job.error_message
    assert execution.state == "succeeded"
    assert execution.submission["publication"]["state"] == "failed"
    with pytest.raises(InputValidationError, match="publication timed out"):
        training_provider.publish(execution)
    assert fake_modal.spawns().count("publish_native_training") == 1
    assert len(fake_modal.sandboxes) == 1
