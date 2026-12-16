import json
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import pytest
from django.db import close_old_connections
from django.utils import timezone
from factories import make_member, make_project, make_user

from modal_shared.modelfam import serve_image_key
from modal_shared.shared import worker_cls_name
from overbae.models import (
    Dataset,
    DeployedModel,
    FinetuningJob,
    InferenceRequest,
    ProjectMembership,
    ResearchAssignment,
    ResearchExperiment,
)
from overbae.services import (
    deployment,
    execution_mandates,
    inference_requests,
    research,
    research_serving,
    research_tools,
)
from overbae.services.research_contract import Serving

pytestmark = [pytest.mark.django_db, pytest.mark.covers("authentication")]

DECISION = {"state": "Observation", "question": "Class?", "kind": "choice", "options": ["A", "B"]}


def owner(project=None, user=None, experiment=None):
    user = user or make_user()
    project = project or make_project(member=user)
    if not ProjectMembership.objects.filter(project=project, user=user).exists():
        make_member(user, project)
    work = research.create(
        project,
        user=user,
        request_key=str(uuid.uuid4()),
        objective="Serve the admitted checkpoint",
        task={"deliverable": "Measured predictions"},
        budget={},
        execution_mandate=execution_mandates.admission(experiment=experiment),
    )
    return work


def leased_model(work, fake_modal, *, ready=True, chat=False):
    identity = "a" * 64
    runtime = {
        "app": "serving-authority-test",
        "environment": "test",
        "lease": {
            "assignment": str(work.pk),
            "allocation": str(uuid.uuid4()),
            "environment": "test",
            "execution_seconds": 120,
            "max_requests": 5,
            "deadline": (timezone.now() + timedelta(minutes=10)).isoformat(),
            "staged_base": {"path": ".base_models/Qwen--Qwen3-8B", "identity": identity},
        },
    }
    job = None
    if not ready:
        dataset = Dataset.objects.create(project=work.project, name="Serving checkpoint")
        job = FinetuningJob.objects.create(
            project=work.project,
            dataset=dataset,
            triggered_by=work.created_by,
            provider="modal",
            base_model="Qwen/Qwen3-8B",
            remote_job_id="run:retained-checkpoint",
            status="succeeded",
        )
    model = DeployedModel.objects.create(
        project=work.project,
        finetuning_job=job,
        model_id="authority-" + str(uuid.uuid4()),
        base_model_id="Qwen/Qwen3-8B",
        status="ready" if ready else "queued",
        deployment_stage="ready" if ready else "weights",
        deployment_deadline=work.deadline,
        deployment_next_poll_at=timezone.now(),
        inference_contract="chat" if chat else "decision",
        checkpoint_hash=identity,
        gpu_type="L4",
        max_model_len=4096,
        weights_path="/weights/.base_models/Qwen--Qwen3-8B" if chat else "/weights/decision",
        adapter_path="/weights/.adapters/retained" if chat else "",
        lora_rank=16,
        serving_runtime=runtime,
    )
    fake_modal.files[".base_models/Qwen--Qwen3-8B/.base-manifest.json"] = json.dumps(
        {"identity": identity}
    ).encode()
    fake_modal.deploy(
        "serving-authority-test",
        "DecisionEndpoint.predict",
        lambda requests: {
            "model_identity": identity,
            "predictions": [
                {"model_identity": identity, **request, "probabilities": [0.7, 0.3]}
                for request in requests
            ],
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 8, "completion_tokens": 0},
        },
        held=True,
    )
    fake_modal.deploy(
        "serving-authority-test", "publish", lambda **_: {"artifact_identity": identity}, held=True
    )
    fake_modal.deploy(
        "overmind-register", "sync_modal_checkpoint_to_s3", lambda **_: {"ok": True}, held=True
    )
    fake_modal.deploy(
        "overmind-inference",
        worker_cls_name("L4", serve_image_key(model.base_model_id), enable_lora=True) + ".infer",
        lambda **_: {
            "status": 200,
            "body": json.dumps(
                {"choices": [{"message": {"content": "Ready"}, "finish_reason": "stop"}]}
            ),
        },
        held=True,
    )
    return model


def admit_inference(work, model):
    arguments = Serving(
        operation="infer",
        deployment=model.pk,
        **(
            {"messages": [{"role": "user", "content": "Ready?"}]}
            if model.inference_contract == "chat"
            else {"decisions": [DECISION]}
        ),
    )
    action = research.claim(
        work.agents.get(parent__isnull=True),
        str(uuid.uuid4()),
        "serving",
        arguments.model_dump(mode="json"),
    )
    with patch("overbae.tasks.inference_requests.inspect_inference_request.apply_async"):
        result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    return action, InferenceRequest.objects.get(pk=result["id"])


def invalidate(work, fault):
    if fault == "stop":
        with patch("overbae.tasks.research.settle_stop.delay"):
            research.stop(work)
    elif fault == "membership":
        ProjectMembership.objects.filter(project=work.project, user=work.created_by).delete()
    elif fault == "inactive_user":
        work.created_by.is_active = False
        work.created_by.save(update_fields=["is_active"])
    elif fault == "inactive_project":
        work.project.is_active = False
        work.project.save(update_fields=["is_active"])
    elif fault == "deadline":
        ResearchAssignment.objects.filter(pk=work.pk).update(
            deadline=timezone.now() - timedelta(seconds=1)
        )
    elif fault in {"observe", "no_serving", "without_serve"}:
        work.refresh_from_db()
        if fault == "observe":
            work.execution_mandate.update(authority="observe", families=["read", "author"])
        elif fault == "no_serving":
            work.execution_mandate["constraints"]["no_serving"] = True
        else:
            work.execution_mandate["families"].remove("serve")
        work.save(update_fields=["execution_mandate"])
    else:
        state, reason = fault.split(":")
        ResearchAssignment.objects.filter(pk=work.pk).update(state=state, result={"reason": reason})


@pytest.mark.parametrize("malformed", [False, True])
def test_serving_waits_for_retained_inference_and_validates_provider_output(fake_modal, malformed):
    work = owner()
    model = leased_model(work, fake_modal)
    fake_modal.deploy(
        "serving-authority-test",
        "DecisionEndpoint.predict",
        lambda requests: {
            "model_identity": model.checkpoint_hash,
            "predictions": [
                {
                    "model_identity": model.checkpoint_hash,
                    **request,
                    "probabilities": [0.8, 0.8] if malformed else [0.8, 0.2],
                }
                for request in requests
            ],
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 8, "completion_tokens": 0},
        },
        held=True,
    )
    _, request = admit_inference(work, model)
    inference_requests.advance(request.pk)
    request.refresh_from_db()
    assert request.state == "running"
    original = request.remote_id
    inference_requests.advance(request.pk)
    request.refresh_from_db()
    assert request.state == "running" and request.remote_id == original
    fake_modal.release("DecisionEndpoint.predict")
    inference_requests.advance(request.pk)
    inference_requests.advance(request.pk)
    request.refresh_from_db()
    assert request.state == ("failed" if malformed else "succeeded")
    assert fake_modal.spawns() == ["DecisionEndpoint.predict"]
    if not malformed:
        assert request.result["predictions"][0]["probabilities"] == [0.8, 0.2]


@pytest.mark.parametrize("effect", ["inference", "deployment"])
@pytest.mark.parametrize(
    "fault",
    [
        "stop",
        "membership",
        "inactive_user",
        "inactive_project",
        "deadline",
        "observe",
        "no_serving",
        "without_serve",
        "exhausted:deadline",
        "blocked:unmet_acceptance",
        "completed:delivered",
        "unmet:acceptance",
    ],
)
def test_queued_research_serving_rechecks_current_authority(fake_modal, effect, fault):
    work = owner()
    model = leased_model(work, fake_modal, ready=effect == "inference")
    action, request = admit_inference(work, model) if effect == "inference" else (None, None)
    invalidate(work, fault)
    if request:
        inference_requests.advance(request.pk)
        request.refresh_from_db()
        assert request.state == "failed"
        assert request.error_code == "serving_prerequisite_failed"
        assert not request.remote_id
        # Immutable replay remains an inspection of the original receipt after revocation.
        replay = inference_requests.submit(
            model, work.created_by, request.request_key, request.payload, source="research"
        )
        assert replay.pk == request.pk
    else:
        deployment.advance_deployment(model.pk)
        model.refresh_from_db()
        assert model.status == "failed"
        assert not model.deployment_dispatching
        assert not model.deployment_call_id
        assert not model.serving_runtime.get("archive_dispatching")
    assert fake_modal.spawns() == []


@pytest.mark.parametrize("effect", ["inference", "deployment"])
@pytest.mark.parametrize(
    "reason", ["model_call_limit", "model_provider_unavailable", "model_provider_rejected"]
)
def test_admitted_serving_survives_only_the_exact_decision_block(fake_modal, effect, reason):
    work = owner()
    model = leased_model(work, fake_modal, ready=effect == "inference")
    _, request = admit_inference(work, model) if effect == "inference" else (None, None)
    state = "exhausted" if reason == "model_call_limit" else "blocked"
    invalidate(work, f"{state}:{reason}")
    if request:
        inference_requests.advance(request.pk)
        request.refresh_from_db()
        assert request.state == "running" and request.remote_id in fake_modal.calls
        assert fake_modal.spawns() == ["DecisionEndpoint.predict"]
    else:
        deployment.advance_deployment(model.pk)
        model.refresh_from_db()
        assert model.deployment_call_id in fake_modal.calls
        assert fake_modal.spawns() == ["sync_modal_checkpoint_to_s3", "publish"]


@pytest.mark.parametrize("principal", ["requester", "lease_owner"])
def test_shared_inference_rechecks_both_retained_principals(fake_modal, principal):
    work = owner()
    experiment = ResearchExperiment.objects.create(
        project=work.project,
        created_by=work.created_by,
        request_key="shared",
        fingerprint="f" * 64,
        name="Shared",
        objective="Serve",
    )
    work.execution_mandate["experiment"] = str(experiment.pk)
    work.save(update_fields=["execution_mandate"])
    requester = owner(work.project, experiment=experiment.pk)
    model = leased_model(work, fake_modal)
    _, request = admit_inference(requester, model)
    invalidate(requester if principal == "requester" else work, "membership")
    inference_requests.advance(request.pk)
    request.refresh_from_db()
    assert request.state == "failed" and not request.remote_id
    assert fake_modal.spawns() == []


@pytest.mark.parametrize("changed", ["allocation", "generation", "principal", "action"])
def test_queued_inference_cannot_rebind_its_retained_effect(fake_modal, changed):
    work = owner()
    model = leased_model(work, fake_modal)
    action, request = admit_inference(work, model)
    if changed == "allocation":
        model.serving_runtime["lease"]["allocation"] = str(uuid.uuid4())
        model.save(update_fields=["serving_runtime"])
    elif changed == "generation":
        model.deployment_generation = uuid.uuid4()
        model.save(update_fields=["deployment_generation"])
    elif changed == "principal":
        substitute = make_user()
        make_member(substitute, work.project)
        ResearchAssignment.objects.filter(pk=work.pk).update(created_by=substitute)
    else:
        action.state = "denied"
        action.save(update_fields=["state"])
    inference_requests.advance(request.pk)
    request.refresh_from_db()
    assert request.state == "failed" and not request.remote_id
    assert fake_modal.spawns() == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fault", ["stop", "membership", "generation", "allocation"])
def test_preparing_inference_does_not_retain_stale_dispatch_authority(fake_modal, fault):
    work = owner()
    model = leased_model(work, fake_modal, chat=True)
    _, request = admit_inference(work, model)
    entered, release = Event(), Event()

    def during_read(path):
        if path.endswith("/.base-manifest.json"):
            entered.set()
            assert release.wait(20), "Preparation was not released"

    def advance():
        close_old_connections()
        try:
            inference_requests.advance(request.pk)
        finally:
            close_old_connections()

    fake_modal.volume_read_handler = during_read
    with (
        patch("overbae.tasks.inference_requests.inspect_inference_request.apply_async"),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        future = pool.submit(advance)
        try:
            assert entered.wait(20), "Inference never reached the provider preparation boundary"
            if fault == "generation":
                model.deployment_generation = uuid.uuid4()
                model.save(update_fields=["deployment_generation"])
            elif fault == "allocation":
                model.serving_runtime["lease"]["allocation"] = str(uuid.uuid4())
                model.save(update_fields=["serving_runtime"])
            else:
                invalidate(work, fault)
        finally:
            release.set()
        future.result(timeout=30)
    request.refresh_from_db()
    assert request.state == "failed" and not request.remote_id
    assert fake_modal.spawns() == []


@pytest.mark.parametrize("boundary", ["archive", "publish"])
def test_deployment_rechecks_authority_after_provider_options(fake_modal, boundary, caplog):
    work = owner()
    model = leased_model(work, fake_modal, ready=False)

    def configured(function):
        expected = "sync_modal_checkpoint_to_s3" if boundary == "archive" else "publish"
        if function.name == expected:
            invalidate(work, "membership")

    fake_modal.function_options_handler = configured
    deployment.advance_deployment(model.pk)
    model.refresh_from_db()
    assert model.status == "failed" and not model.deployment_dispatching
    assert not model.deployment_call_id
    assert not model.serving_runtime.get("archive_dispatching")
    assert fake_modal.spawns() == ([] if boundary == "archive" else ["sync_modal_checkpoint_to_s3"])
    assert not [
        record
        for record in caplog.records
        if record.name == deployment.__name__ and record.levelno >= logging.ERROR
    ]


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("acknowledged", [False, True])
def test_revoked_serving_retains_original_calls_and_still_cancels(fake_modal, acknowledged):
    work = owner()
    model = leased_model(work, fake_modal)
    _, request = admit_inference(work, model)

    def acknowledgement(call):
        if not acknowledged:
            raise TimeoutError("Provider accepted the original call; response was lost")

    fake_modal.function_spawn_acknowledger = acknowledgement
    inference_requests.advance(request.pk)
    [original] = fake_modal.calls.values()
    request.refresh_from_db()
    assert request.remote_id == (original.object_id if acknowledged else "")
    invalidate(work, "membership")
    for _ in range(2):
        research_serving.reconcile(work)
    request.refresh_from_db()
    model.refresh_from_db()
    assert model.serving_runtime["lease"]["closed_at"]
    assert fake_modal.spawns() == ["DecisionEndpoint.predict"]
    if acknowledged:
        assert request.state == "failed"
        assert any(call_id == original.object_id for call_id, _ in fake_modal.cancelled)
    else:
        assert request.state == "submission_unknown" and not request.remote_id
        assert original.state == "pending"
        assert fake_modal.cancelled == []


@pytest.mark.covers("recovery")
def test_late_provider_observation_survives_requester_revocation(fake_modal):
    work = owner()
    model = leased_model(work, fake_modal)
    _, request = admit_inference(work, model)
    inference_requests.advance(request.pk)
    [original] = fake_modal.calls.values()
    invalidate(work, "membership")
    original.run()
    inference_requests.advance(request.pk)
    request.refresh_from_db()
    assert request.state == "succeeded"
    assert request.remote_id == original.object_id
    assert fake_modal.spawns() == ["DecisionEndpoint.predict"]


@pytest.mark.covers("work-once")
def test_unbounded_user_inference_keeps_its_original_dispatch_contract(fake_modal):
    work = owner()
    model = leased_model(work, fake_modal)
    model.serving_runtime = {"app": "serving-authority-test", "environment": "test"}
    model.save(update_fields=["serving_runtime"])
    request = inference_requests.submit(
        model, work.created_by, "user-request", {"decisions": [DECISION]}
    )
    fake_modal.deploy("serving-authority-test", "inference_request", lambda *args: {}, held=True)
    invalidate(work, "stop")
    inference_requests.advance(request.pk)
    request.refresh_from_db()
    assert request.state == "running" and request.remote_id in fake_modal.calls
    assert fake_modal.spawns() == ["inference_request"]


@pytest.mark.covers("recovery")
@pytest.mark.parametrize("acknowledged", [False, True])
def test_archive_acknowledgement_after_revocation_is_never_replaced(fake_modal, acknowledged):
    work = owner()
    model = leased_model(work, fake_modal, ready=False)

    def acknowledgement(call):
        invalidate(work, "membership")
        if not acknowledged:
            raise TimeoutError("Original archive accepted; acknowledgement lost")

    fake_modal.function_spawn_acknowledger = acknowledgement
    deployment.advance_deployment(model.pk)
    [original] = fake_modal.calls.values()
    model.refresh_from_db()
    assert model.status == "failed" and not model.deployment_dispatching
    assert fake_modal.spawns() == ["sync_modal_checkpoint_to_s3"]
    for _ in range(2):
        model.deployment_next_poll_at = timezone.now()
        model.save(update_fields=["deployment_next_poll_at"])
        research_serving.reconcile(work)
    model.refresh_from_db()
    assert fake_modal.spawns() == ["sync_modal_checkpoint_to_s3"]
    if acknowledged:
        assert model.serving_runtime["archive_call_id"] == original.object_id
        assert model.serving_runtime["archive_terminal"]
        assert any(call_id == original.object_id for call_id, _ in fake_modal.cancelled)
    else:
        assert model.serving_runtime["archive_dispatching"]
        assert not model.serving_runtime.get("archive_call_id")
        assert original.state == "pending"
        assert fake_modal.cancelled == []


def test_qualification_lock_preserves_the_admitted_serving_effect(fake_modal):
    work = owner()
    model = leased_model(work, fake_modal)
    _, request = admit_inference(work, model)
    ResearchAssignment.objects.filter(pk=work.pk).update(result={"selection_locked": True})
    inference_requests.advance(request.pk)
    request.refresh_from_db()
    assert request.state == "running" and request.remote_id in fake_modal.calls
    assert fake_modal.spawns() == ["DecisionEndpoint.predict"]


@pytest.mark.parametrize("owner_state", ["completed", "unmet"])
def test_active_requester_can_use_a_completed_owners_ready_lease(fake_modal, owner_state):
    work = owner()
    experiment = ResearchExperiment.objects.create(
        project=work.project,
        created_by=work.created_by,
        request_key="completed-serving",
        fingerprint="f" * 64,
        name="Completed serving",
        objective="Serve",
    )
    work.execution_mandate["experiment"] = str(experiment.pk)
    work.save(update_fields=["execution_mandate"])
    requester = owner(work.project, experiment=experiment.pk)
    model = leased_model(work, fake_modal)
    ResearchAssignment.objects.filter(pk=work.pk).update(state=owner_state)
    research_serving.reconcile(work)
    _, request = admit_inference(requester, model)
    inference_requests.advance(request.pk)
    request.refresh_from_db()
    assert request.state == "running" and request.remote_id in fake_modal.calls
    assert fake_modal.spawns() == ["DecisionEndpoint.predict"]


def test_archived_call_needs_provider_evidence_before_cancellation_is_terminal(fake_modal):
    model = DeployedModel.objects.create(
        project=make_project(),
        model_id="retained-archive",
        status="failed",
        serving_runtime={"archive_call_id": "fc-retained-archive"},
    )
    call = fake_modal.adopt("fc-retained-archive", cancel_deferred=True)
    call.unreachable = TimeoutError("Provider status temporarily unavailable")
    research_serving.stop(model)
    model.refresh_from_db()
    assert model.serving_runtime["archive_cancellation"]["terminal"] is None
    assert not model.serving_runtime.get("archive_terminal")
    call.unreachable = None
    research_serving.stop(model)
    model.refresh_from_db()
    assert model.serving_runtime["archive_cancellation"]["terminal"] is False
    assert not model.serving_runtime.get("archive_terminal")
    call.cancel_deferred = False
    research_serving.stop(model)
    model.refresh_from_db()
    observed = model.serving_runtime["archive_cancellation"]
    assert observed["terminal"] is True and observed["call_id"] == call.object_id
    counts = len(fake_modal.cancelled)
    research_serving.stop(model)
    model.refresh_from_db()
    assert len(fake_modal.cancelled) == counts
    assert model.serving_runtime["archive_cancellation"] == observed
