from copy import deepcopy

import pytest
from conftest import frozen_dataset
from factories import archive_assignment, make_project, make_user

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import Cell, Dataset, DatasetPipelineRun, Project, User
from overbae.services import (
    execution_mandates,
    research,
    research_tools,
)
from overbae.services.datasets import land, measure, paths, store
from overbae.services.workshop_agent import agent as workshop_agent
from overbae.services.workshop_agent import conversation, lifecycle
from overbae.services.workshop_agent.contracts import StartTask

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def setup_project_inputs():
    user = make_user()
    project = make_project(member=user)
    return project, user, frozen_dataset(project, contract="eval")


def admitted(project, user, source, *, authority="act", key="admitted"):
    mandate = execution_mandates.admission(roots=[f"cell:{source.pk}"], authority=authority)
    mandate["sources"][0]["fingerprint"] = source.fingerprint
    return research.create(
        project,
        user=user,
        objective="Inspect the selected data",
        task={"deliverable": "Report"},
        context_roots=[f"cell:{source.pk}"],
        request_key=key,
        budget={},
        execution_mandate=mandate,
    )


def test_child_inherits_a_fingerprint_pin_but_cannot_replace_it():
    project, user, dataset = setup_project_inputs()
    assignment = admitted(project, user, dataset.active_cell)
    child = execution_mandates.admission(roots=[f"cell:{dataset.active_cell.pk}"])
    inherited = execution_mandates.intersect(assignment.execution_mandate, child)
    assert inherited["sources"][0]["fingerprint"] == dataset.active_cell.fingerprint
    child["sources"][0]["fingerprint"] = "f" * 64
    with pytest.raises(InputValidationError):
        execution_mandates.intersect(assignment.execution_mandate, child)


def test_an_empty_source_grant_does_not_allow_other_project_data():
    project, user, dataset = setup_project_inputs()
    assignment = research.create(
        project,
        user=user,
        request_key="no-sources",
        objective="Inspect the request",
        task={"deliverable": "Report"},
        budget={},
    )
    assert (
        research_tools.source_cell(assignment, dataset.active_cell.pk).pk == dataset.active_cell.pk
    )
    _, _, foreign = setup_project_inputs()
    with pytest.raises(InputValidationError):
        execution_mandates.require_cell(
            assignment.execution_mandate, foreign.active_cell, assignment=assignment
        )


def test_omitting_a_mandate_on_retry_recovers_its_retained_observation_authority():
    project, user, dataset = setup_project_inputs()
    assignment = admitted(project, user, dataset.active_cell, authority="observe")
    original = deepcopy(assignment.execution_mandate)
    request = dict(
        user=user,
        objective="Inspect the selected data",
        task={"deliverable": "Report"},
        context_roots=[f"cell:{dataset.active_cell.pk}"],
        request_key="admitted",
        budget={},
    )
    replayed = research.create(project, **request)
    assert replayed.pk == assignment.pk and replayed.execution_mandate == original
    with pytest.raises(InputValidationError):
        research.create(
            project,
            **request,
            execution_mandate=execution_mandates.admission(
                roots=[f"cell:{dataset.active_cell.pk}"]
            ),
        )


def test_observation_blocks_delegated_preparation_at_the_actual_task_admission():
    project, user, dataset = setup_project_inputs()
    assignment = admitted(project, user, dataset.active_cell, authority="observe")
    with pytest.raises(DatasetError) as refused:
        lifecycle.start(
            lifecycle.NativeGrant(
                project,
                user,
                parent_assignment=assignment,
                execution_mandate=assignment.execution_mandate,
            ),
            StartTask(dataset=dataset.pk, objective="Prepare", request_key="delegated"),
        )
    assert getattr(refused.value, "code", None) == "permission_denied"
    assert not assignment.workshop_tasks.exists()


def test_parent_cancellation_blocks_workshop_effects_after_delegation():
    project, user, dataset = setup_project_inputs()
    source = dataset.active_cell
    assignment = admitted(project, user, source)
    task = lifecycle.start(
        lifecycle.NativeGrant(
            project,
            user,
            parent_assignment=assignment,
            execution_mandate=assignment.execution_mandate,
        ),
        StartTask(dataset=dataset.pk, objective="Prepare", request_key="delegated"),
    )
    action, _ = lifecycle.claim(task.pk, 0, "prepare_workshop_environment", {})
    research.stop(assignment)
    turn = workshop_agent.Turn(task, source, {"turn": 1, "publications": []}, action)
    with pytest.raises(DatasetError) as refused:
        turn.prepare("New preparation", {})
    assert getattr(refused.value, "code", None) in {"permission_denied", "dataset_busy"}
    assert not DatasetPipelineRun.objects.filter(dataset=task.dataset).exists()


def test_workshop_reads_new_published_versions_but_rejects_changed_pinned_content():
    project, user, dataset = setup_project_inputs()
    pinned = dataset.active_cell
    assignment = admitted(project, user, pinned)
    task = lifecycle.start(
        lifecycle.NativeGrant(
            project,
            user,
            parent_assignment=assignment,
            execution_mandate=assignment.execution_mandate,
        ),
        StartTask(dataset=dataset.pk, objective="Prepare", request_key="delegated"),
    )
    unadmitted = Cell.objects.create(dataset=dataset, position=1, title="New version")
    path = paths.cell_path(dataset.pk, unadmitted.pk)
    store.write_rows(path, [{"input": "unadmitted", "expected_output": "new"}])
    measure.frame(dataset, unadmitted, path)
    lifecycle.source(task, unadmitted)
    pinned.fingerprint = "f" * 64
    with pytest.raises(InputValidationError, match="fingerprint"):
        lifecycle.source(task, pinned)


def test_delegated_workshop_history_cannot_import_another_tasks_source_scope():
    project, user, dataset = setup_project_inputs()
    context = Dataset.objects.create(project=project, name="Restricted reference")
    land.land_rows(context, [{"input": "private reference", "expected_output": "secret answer"}])
    prior = lifecycle.start(
        lifecycle.NativeGrant(project, user),
        StartTask(
            dataset=dataset.pk,
            objective="Compare both inputs",
            context_datasets=[context.pk],
            request_key="broad-history",
        ),
    )
    workshop_agent.settle(
        prior, workshop_agent.load(prior), "completed", "The reference says secret answer"
    )
    assignment = admitted(project, user, dataset.active_cell)
    task = lifecycle.start(
        lifecycle.NativeGrant(
            project,
            user,
            parent_assignment=assignment,
            execution_mandate=assignment.execution_mandate,
        ),
        StartTask(
            dataset=dataset.pk,
            objective="Inspect only the admitted input",
            request_key="narrow-history",
        ),
    )
    assert conversation.history(task) == []
    source, previous = workshop_agent.pinned(task)
    assert workshop_agent.briefing(task, source, previous)["conversation"] == []
    assert prior.chat_events.filter(message__text="The reference says secret answer").exists()


def test_child_source_selection_requires_project_authority_and_preserves_pins():
    _, _, dataset = setup_project_inputs()
    parent = execution_mandates.admission(roots=[f"dataset:{dataset.pk}"])
    child = execution_mandates.admission(roots=[f"cell:{dataset.active_cell.pk}"])
    with pytest.raises(InputValidationError, match="project authority"):
        execution_mandates.intersect(parent, child)
    inherited = execution_mandates.intersect(parent, child, project=dataset.project)
    assert inherited["sources"][0]["fingerprint"] == dataset.active_cell.fingerprint
    _, _, foreign = setup_project_inputs()
    child = execution_mandates.admission(roots=[f"cell:{foreign.active_cell.pk}"])
    with pytest.raises(InputValidationError, match="project"):
        execution_mandates.intersect(parent, child, project=dataset.project)


def test_retained_parent_receipt_cannot_authorize_new_workshop_work():
    project, user, dataset = setup_project_inputs()
    parent = admitted(project, user, dataset.active_cell)
    execution = archive_assignment(parent)
    scope = execution.scopes.create(document=execution.document)
    receipt = execution.nodes.create(scope=scope, node="inspect", identity="c" * 64)
    child = admitted(project, user, dataset.active_cell, key=f"flow-research:{receipt.pk}")
    child.specification["task"].update(flow_run=str(parent.pk), node=receipt.node)
    child.save(update_fields=["specification"])
    action = parent.agents.get(parent__isnull=True).actions.create(
        request_key="delegate",
        fingerprint="d" * 64,
        tool="adaptive_research",
        state="completed",
        result={"assignment": str(child.pk)},
    )
    receipt.action = action
    receipt.save(update_fields=["action"])
    assert execution_mandates.parent_assignment(child).pk == parent.pk
    with pytest.raises(InputValidationError, match="authority"):
        lifecycle.start(
            lifecycle.NativeGrant(
                project, user, parent_assignment=child, execution_mandate=child.execution_mandate
            ),
            StartTask(
                dataset=dataset.pk, objective="Prepare development data", request_key="delayed"
            ),
        )
    assert not child.workshop_tasks.exists()


@pytest.mark.parametrize("revocation", ["user", "project"])
def test_retained_related_objects_do_not_preserve_revoked_execution_authority(revocation):
    project, user, _ = setup_project_inputs()
    owner = research.create(
        project,
        user=user,
        request_key="cached-principal",
        objective="Inspect retained evidence",
        task={"deliverable": "Report"},
        budget={},
    )
    assert owner.created_by.is_active and owner.project.is_active
    if revocation == "user":
        User.objects.filter(pk=owner.created_by_id).update(is_active=False)
    else:
        Project.objects.filter(pk=owner.project_id).update(is_active=False)
    with pytest.raises(InputValidationError):
        execution_mandates.require(owner, "read")
