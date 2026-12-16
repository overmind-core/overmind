import io
import json
import zipfile
from datetime import timedelta
from threading import Event
from types import SimpleNamespace

import modal
import pytest
from django.db import connection
from django.utils import timezone
from factories import make_project, make_user, settle_stop
from test_execution_settlement import in_worker

from overbae.core.errors import InputValidationError
from overbae.models import (
    Dataset,
    ProjectMembership,
    ResearchAction,
    ResearchArtifact,
    ResearchAssignment,
)
from overbae.services import (
    research,
    research_agent,
    research_effects,
    research_qualification,
    research_tools,
)
from overbae.services.datasets import land
from overbae.services.research_contract import Artifact
from overbae.tasks.research import qualify

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("spend-stops")]


@pytest.fixture
def qualification_provider(fake_modal, monkeypatch):
    provider = SimpleNamespace(
        cloud=fake_modal,
        creating=Event(),
        release_create=Event(),
        active=Event(),
        release_result=Event(),
        hold_create=False,
        hold_result=False,
        defer_exit=False,
        terminations=[],
        lookups=[],
    )
    create = modal.Sandbox.create
    lookup = modal.Sandbox.from_name

    def create_sandbox(*args, **kwargs):
        sandbox = create(*args, **kwargs)
        provider.creating.set()
        if provider.hold_create:
            assert provider.release_create.wait(20), "Creation acknowledgement was not released"
        return sandbox

    def from_name(*args, **kwargs):
        provider.lookups.append((args, kwargs))
        return lookup(*args, **kwargs)

    def terminate(sandbox, **kwargs):
        provider.terminations.append(sandbox.object_id)
        if not provider.defer_exit:
            sandbox.exit_code = 137

    def execute(*args, sandbox, **kwargs):
        assert args == ("python", "-m", "agent_runtime.predict", "/evaluation")
        inputs = json.loads(sandbox.files["/evaluation/inputs.json"])
        provider.active.set()

        def output():
            if provider.hold_result:
                assert provider.release_result.wait(20), "Predictor result was not released"
            yield (
                "OVERMIND_PREDICTIONS=" + json.dumps([0.1, 0.9] * (len(inputs) // 2)) + "\n"
            ).encode()

        return SimpleNamespace(stdout=output(), stderr=iter(()), wait=lambda: 0)

    monkeypatch.setattr(modal.Sandbox, "create", create_sandbox)
    monkeypatch.setattr(modal.Sandbox, "from_name", from_name)
    monkeypatch.setattr(modal.Sandbox, "terminate", terminate)
    fake_modal.sandbox_exec_handler = execute
    return provider


def qualification_case(*, state="completed"):
    user = make_user()
    project = make_project(member=user)
    data = Dataset.objects.create(project=project, name="Independent final cases", intent="train")
    land.land_rows(
        data, [{"input": f"example-{i}", "expected_output": str(i % 2)} for i in range(4)]
    )
    data.refresh_from_db()
    work = research.create(
        project,
        user=user,
        request_key="independent-final",
        objective="Retain the selected predictor",
        task={"deliverable": "Selected model"},
        budget={},
        context_roots=[f"cell:{data.source.pk}"],
        sealed_cells=[str(data.source.pk)],
    )
    lead = work.agents.get(parent__isnull=True)
    retained = research.claim(lead, "selected-model", "artifact", {})
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("predict.py", "def predict(inputs):\n    return [0.5] * len(inputs)\n")
    model = research.retain(
        retained,
        Artifact(path="predictor.zip", title="Selected predictor", kind="model"),
        bundle.getvalue(),
    )
    research.complete(retained, research.artifact_record(model), cost=0)
    work.state, work.result = state, {"artifacts": [str(model.pk)]}
    work.completed_at = timezone.now()
    work.save(update_fields=["state", "result", "completed_at"])
    work.agents.update(state="completed", completed_at=timezone.now())
    action = research_qualification.request(
        work, artifact=model.pk, cell=data.source.pk, request_key="final"
    )
    return work, action, model


def assert_unsettled(work, action):
    work.refresh_from_db()
    action.refresh_from_db()
    assert work.state == "stopping"
    assert research_tools.pending_work(work)
    assert research_effects.pending(ResearchAssignment.objects.filter(pk=work.pk))
    assert research_qualification.pending_actions([work.pk]).filter(pk=action.pk).exists()
    assert action.result.get("sandbox_cleanup_exit_code") is None
    assert not work.artifacts.filter(kind="evaluation").exists()


@pytest.mark.parametrize("state", ["completed", "unmet"])
def test_terminal_research_keeps_its_admitted_independent_qualification(
    qualification_provider, state
):
    work, action, _ = qualification_case(state=state)
    research_agent.reconcile(work)
    action.refresh_from_db()
    assert action.state == "pending"
    research_qualification.execute(action.pk)
    action.refresh_from_db()
    assert action.state == "completed", action.result
    assert action.result["rows"] == 4 and "metrics" in action.result
    assert work.artifacts.filter(kind="evaluation").count() == 1
    assert not research_qualification.pending_actions([work.pk]).exists()
    assert len(qualification_provider.cloud.sandboxes) == 1


def test_stop_before_qualification_submission_cancels_the_queued_receipt(qualification_provider):
    work, action, _ = qualification_case()
    research.stop(work)
    assert settle_stop(work.pk)
    research_qualification.execute(action.pk)
    action.refresh_from_db()
    work.refresh_from_db()
    assert work.state == "cancelled"
    assert action.state == "denied" and action.cost_usd == 0
    assert not qualification_provider.cloud.sandboxes
    assert not work.artifacts.filter(kind="evaluation").exists()


@pytest.mark.parametrize("revocation", ["membership", "deadline", "mandate"])
def test_queued_qualification_rechecks_its_retained_authority(qualification_provider, revocation):
    work, action, _ = qualification_case()
    if revocation == "membership":
        ProjectMembership.objects.filter(project=work.project, user=work.created_by).delete()
    elif revocation == "deadline":
        work.deadline = timezone.now() - timedelta(seconds=1)
        work.save(update_fields=["deadline"])
    else:
        work.execution_mandate["families"].remove("qualify")
        work.save(update_fields=["execution_mandate"])
    research_qualification.execute(action.pk)
    action.refresh_from_db()
    assert action.state == "denied"
    assert not qualification_provider.cloud.sandboxes


def test_stop_during_qualification_preparation_prevents_provider_creation(qualification_provider):
    work, action, model = qualification_case()
    preparing, release = Event(), Event()

    def execute():
        def observe(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if (
                not preparing.is_set()
                and sql.startswith("SELECT")
                and f'FROM "{ResearchArtifact._meta.db_table}"' in sql
                and str(model.pk) in {str(value) for value in params}
            ):
                preparing.set()
                assert release.wait(20), "Preparation was not released"
            return result

        with connection.execute_wrapper(observe):
            return research_qualification.execute(action.pk)

    with in_worker(execute) as future:
        try:
            assert preparing.wait(20), "The qualification did not begin preparation"
            research.stop(work)
            assert settle_stop(work.pk)
        finally:
            release.set()
        future.result(timeout=20)
    assert not qualification_provider.cloud.sandboxes
    assert not work.artifacts.filter(kind="evaluation").exists()
    action.refresh_from_db()
    assert action.state == "denied"


@pytest.mark.parametrize("stage", ["creation", "predictor"])
def test_stop_waits_for_the_original_qualification_sandbox_exit(qualification_provider, stage):
    provider = qualification_provider
    work, action, _ = qualification_case()
    provider.defer_exit = True
    provider.hold_create = stage == "creation"
    provider.hold_result = stage == "predictor"
    with in_worker(lambda: research_qualification.execute(action.pk)) as future:
        try:
            assert (provider.creating if stage == "creation" else provider.active).wait(20)
            research.stop(work)
            assert not settle_stop(work.pk)
            assert_unsettled(work, action)
        finally:
            provider.release_create.set()
            provider.release_result.set()
        future.result(timeout=20)
    assert_unsettled(work, action)
    assert len(provider.cloud.sandboxes) == 1
    if stage == "creation":
        assert not provider.active.is_set()
        assert not next(iter(provider.cloud.sandboxes.values())).files
    sandbox = next(iter(provider.cloud.sandboxes.values()))
    sandbox.exit_code = 137
    research_qualification.reconcile(action)
    assert settle_stop(work.pk)
    research_qualification.execute(action.pk)
    work.refresh_from_db()
    assert work.state == "cancelled"
    assert len(provider.cloud.sandboxes) == 1
    assert not work.artifacts.filter(kind="evaluation").exists()


def test_lost_qualification_create_ack_keeps_original_identity_until_exit(
    qualification_provider, monkeypatch
):
    provider = qualification_provider
    monkeypatch.setenv("MODAL_ENVIRONMENT", "qualification-original")
    work, action, _ = qualification_case()
    provider.cloud.sandbox_create_error = TimeoutError("Creation acknowledgement lost")
    provider.cloud.sandbox_lookup_error = modal.exception.NotFoundError("Not yet discoverable")
    research_qualification.execute(action.pk)
    action.refresh_from_db()
    assert action.state == "unknown"
    assert len(provider.cloud.sandboxes) == 1
    with pytest.raises(InputValidationError, match="Settle independent qualification"):
        research.resume(
            work, request_key="resume-with-unknown-final", instructions="Continue the study"
        )
    monkeypatch.setenv("MODAL_ENVIRONMENT", "qualification-replacement")
    research.stop(work)
    assert not settle_stop(work.pk)
    assert_unsettled(work, action)
    research_qualification.execute(action.pk)
    provider.cloud.sandbox_lookup_error = None
    provider.defer_exit = True
    research_qualification.reconcile(action)
    assert_unsettled(work, action)
    assert provider.lookups and all(
        options["environment_name"] == "qualification-original" for _, options in provider.lookups
    )
    sandbox = next(iter(provider.cloud.sandboxes.values()))
    sandbox.exit_code = 137
    research_qualification.reconcile(action)
    assert settle_stop(work.pk)
    assert len(provider.cloud.sandboxes) == 1
    assert not provider.active.is_set()
    assert not work.artifacts.filter(kind="evaluation").exists()


def test_a_qualification_that_lost_its_worker_is_settled_at_its_next_look(qualification_provider):
    work, action, _ = qualification_case()
    started = timezone.now() - timedelta(minutes=10)
    result = {"creation_started": False, "sandbox_name": "q", "environment": "test"}
    ResearchAction.objects.filter(pk=action.pk).update(
        state="running", started_at=started, result=result
    )
    assert qualify(str(action.pk)) is None
    action.refresh_from_db()
    assert action.state not in {"pending", "running"}
    assert not qualification_provider.cloud.sandboxes
