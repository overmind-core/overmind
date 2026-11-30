from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone
from test_experiment_engine import checkpoint_schema as checkpoint_schema
from test_experiment_engine import flow, investigating
from test_research_experiments import setup_experiment
from test_training_campaigns import campaign_setup
from test_training_live_campaign import active_campaign, control_decision

from overbae.core.errors import InputValidationError
from overbae.models import Cell, Dataset, DatasetPipelineRun, Project, User
from overbae.services import (
    execution_mandates,
    research,
    research_experiments,
    research_tools,
    training_campaign_agent,
    training_campaigns,
    training_execution,
)
from overbae.services.datasets import land, measure, paths, store
from overbae.services.datasets.lifecycle import DatasetError
from overbae.services.training_campaign_contract import CampaignDecision
from overbae.services.workshop_agent import agent as workshop_agent
from overbae.services.workshop_agent import conversation, lifecycle
from overbae.services.workshop_agent.contracts import StartTask

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def admitted(experiment, user, source, *, authority="act", key="admitted"):
    mandate = execution_mandates.admission(
        roots=[f"cell:{source.pk}"], experiment=experiment.pk, authority=authority
    )
    mandate["sources"][0]["fingerprint"] = source.fingerprint
    return research_experiments.start(
        experiment,
        user,
        revision=experiment.version,
        request_key=key,
        budget={},
        execution_mandate=mandate,
    )


def test_child_inherits_a_fingerprint_pin_but_cannot_replace_it():
    experiment, user, dataset = setup_experiment()
    assignment = admitted(experiment, user, dataset.active_cell)
    child = execution_mandates.admission(roots=[f"cell:{dataset.active_cell.pk}"])
    inherited = execution_mandates.intersect(assignment.execution_mandate, child)
    assert inherited["sources"][0]["fingerprint"] == dataset.active_cell.fingerprint
    child["sources"][0]["fingerprint"] = "f" * 64
    with pytest.raises(InputValidationError):
        execution_mandates.intersect(assignment.execution_mandate, child)


def test_an_empty_source_grant_does_not_allow_other_project_data():
    experiment, user, dataset = setup_experiment()
    assignment = research.create(
        experiment.project,
        user=user,
        request_key="no-sources",
        objective="Inspect the request",
        task={"deliverable": "Report"},
        budget={},
    )
    assert (
        research_tools.source_cell(assignment, dataset.active_cell.pk).pk == dataset.active_cell.pk
    )
    _, _, foreign = setup_experiment()
    with pytest.raises(InputValidationError):
        execution_mandates.require_cell(
            assignment.execution_mandate, foreign.active_cell, assignment=assignment
        )


def test_omitting_a_mandate_on_retry_recovers_its_retained_observation_authority():
    experiment, user, dataset = setup_experiment()
    assignment = admitted(experiment, user, dataset.active_cell, authority="observe")
    original = deepcopy(assignment.execution_mandate)
    replayed = research_experiments.start(
        experiment, user, revision=experiment.version, request_key="admitted", budget={}
    )
    assert replayed.pk == assignment.pk
    assert replayed.execution_mandate == original
    with pytest.raises(InputValidationError):
        research_experiments.start(
            experiment,
            user,
            revision=experiment.version,
            request_key="admitted",
            budget={},
            execution_mandate=execution_mandates.admission(
                roots=[f"cell:{dataset.active_cell.pk}"]
            ),
        )


def test_observation_blocks_delegated_preparation_at_the_actual_task_admission():
    experiment, user, dataset = setup_experiment()
    assignment = admitted(experiment, user, dataset.active_cell, authority="observe")
    with pytest.raises(DatasetError) as refused:
        lifecycle.start(
            lifecycle.NativeGrant(
                experiment.project,
                user,
                parent_assignment=assignment,
                execution_mandate=assignment.execution_mandate,
            ),
            StartTask(dataset=dataset.pk, objective="Prepare", request_key="delegated"),
        )
    assert getattr(refused.value, "code", None) == "permission_denied"
    assert not assignment.workshop_tasks.exists()


def test_parent_cancellation_blocks_workshop_effects_after_delegation():
    experiment, user, dataset = setup_experiment()
    source = dataset.active_cell
    assignment = admitted(experiment, user, source)
    task = lifecycle.start(
        lifecycle.NativeGrant(
            experiment.project,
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
    experiment, user, dataset = setup_experiment()
    pinned = dataset.active_cell
    assignment = admitted(experiment, user, pinned)
    task = lifecycle.start(
        lifecycle.NativeGrant(
            experiment.project,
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
    experiment, user, dataset = setup_experiment()
    context = Dataset.objects.create(project=experiment.project, name="Restricted reference")
    land.land_rows(context, [{"input": "private reference", "expected_output": "secret answer"}])
    prior = lifecycle.start(
        lifecycle.NativeGrant(experiment.project, user),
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
    assignment = admitted(experiment, user, dataset.active_cell)
    task = lifecycle.start(
        lifecycle.NativeGrant(
            experiment.project,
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


@pytest.mark.parametrize("admission", ["unrelated", "source", "sealed"])
def test_campaign_final_data_is_available_regardless_of_attachment_or_historical_seal(
    settings, tmp_path, admission
):
    campaign, values = campaign_setup(settings, tmp_path, with_final=True)
    roots = [f"cell:{values[role]}" for role in ("train_cell", "development_cell")]
    if admission == "source":
        roots.append(f"cell:{values['final_cell']}")
    assignment = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="restricted-final",
        objective="Train within the admitted data",
        task={"deliverable": "Measured candidate"},
        context_roots=roots,
        sealed_cells=[values["final_cell"]] if admission == "sealed" else [],
        budget={},
        execution_mandate=execution_mandates.admission(roots=roots),
    )
    before = assignment.campaigns.count()

    def create():
        return training_campaigns.create(
            campaign.project,
            user=campaign.created_by,
            research_assignment=assignment,
            decision_agent=assignment.agents.get(parent__isnull=True),
            **{**values, "request_key": "unadmitted-final"},
        )

    admitted_campaign = create()
    assert str(admitted_campaign.final_cell_id) == values["final_cell"]
    assert assignment.campaigns.count() == before + 1


def test_observe_planner_records_a_control_recommendation_without_executing(settings, tmp_path):
    campaign, execution = active_campaign(settings, tmp_path)
    assignment = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="observe-active",
        objective="Observe existing training",
        task={"deliverable": "Report"},
        budget={},
        execution_mandate=execution_mandates.admission(
            roots=[
                f"cell:{campaign.specification['inputs'][role]['cell']}"
                for role in ("train", "development")
            ],
            authority="observe",
        ),
    )
    campaign.research_assignment = assignment
    campaign.specification["supervision"]["authority"] = "observe"
    campaign.save(update_fields=["research_assignment", "specification"])
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    accepted = training_campaign_agent.accept(
        episode,
        CampaignDecision.model_validate(
            {
                "action": "control",
                "proposal": None,
                "control": {
                    "execution": str(execution.pk),
                    "expected_revision": execution.revision,
                    "operation": "checkpoint",
                },
                "rationale": "Retain evidence",
                "evidence": [f"campaign:{campaign.pk}"],
            }
        ),
        {},
    )
    assert accepted.result["action"] == "recommend"
    assert not execution.controls.exists()
    assert training_campaign_agent.claim(campaign) is None


def test_observe_campaign_cannot_qualify_after_bookkeeping_selection(settings, tmp_path):
    campaign, _ = active_campaign(settings, tmp_path)
    campaign.specification["supervision"]["authority"] = "observe"
    campaign.state = "selected"
    campaign.save(update_fields=["specification", "state"])
    with pytest.raises(InputValidationError):
        training_campaigns.qualify(campaign)
    campaign.refresh_from_db()
    assert campaign.evaluation_id is None


def test_child_source_selection_requires_project_authority_and_preserves_pins():
    _, _, dataset = setup_experiment()
    parent = execution_mandates.admission(roots=[f"dataset:{dataset.pk}"])
    child = execution_mandates.admission(roots=[f"cell:{dataset.active_cell.pk}"])
    with pytest.raises(InputValidationError, match="project authority"):
        execution_mandates.intersect(parent, child)
    inherited = execution_mandates.intersect(parent, child, project=dataset.project)
    assert inherited["sources"][0]["fingerprint"] == dataset.active_cell.fingerprint
    _, _, foreign = setup_experiment()
    child = execution_mandates.admission(roots=[f"cell:{foreign.active_cell.pk}"])
    with pytest.raises(InputValidationError, match="project"):
        execution_mandates.intersect(parent, child, project=dataset.project)


def test_inherited_fixed_recipe_reaches_the_campaign_and_rejects_a_conflicting_trial(
    settings, tmp_path
):
    from test_training_campaigns import campaign_setup, proposal

    first, values = campaign_setup(settings, tmp_path)
    assignment = research.create(
        first.project,
        user=first.created_by,
        request_key="fixed-recipe",
        objective="Train with a fixed seed",
        task={"deliverable": "Measured candidate"},
        budget={},
        execution_mandate=execution_mandates.admission(
            roots=[f"cell:{values[role]}" for role in ("train_cell", "development_cell")],
            explicit={"fixed_recipe": {"hyperparameters": {"seed": 713}}},
        ),
    )
    campaign = training_campaigns.create(
        first.project,
        user=first.created_by,
        research_assignment=assignment,
        decision_agent=assignment.agents.get(parent__isnull=True),
        **{**values, "request_key": "inherited", "fixed_recipe": {}},
    )
    with pytest.raises(InputValidationError):
        training_campaigns.propose(
            campaign, proposal=proposal(hyperparameters={"seed": 714}), request_key="escape"
        )
    assert not campaign.trials.exists()


@pytest.mark.parametrize(
    "changed", ["stop", "deadline", "missing", "malformed", "request_key", "contradictory"]
)
def test_adaptive_child_checks_its_retained_parent_before_workshop_admission(changed):
    experiment, user = flow()
    parent, receipt, child = investigating(experiment, user)
    assert execution_mandates.require(child, "prepare")["authority"] == "act"
    if changed == "stop":
        with patch("overbae.tasks.research.settle_stop.delay"):
            research.stop(parent)
    elif changed == "deadline":
        parent.deadline = timezone.now() - timedelta(seconds=1)
        parent.save(update_fields=["deadline"])
    elif changed == "request_key":
        child.request_key = "unrelated-child"
        child.save(update_fields=["request_key"])
    else:
        task = child.specification["task"]
        if changed == "contradictory":
            task["controller_action"] = str(receipt.action_id)
        else:
            task["flow_run"] = str(uuid4()) if changed == "missing" else "not-a-uuid"
        child.save(update_fields=["specification"])
    child.refresh_from_db()
    assert child.state == "running"
    source = child.specification["task"]["inputs"]["data"]
    with pytest.raises(InputValidationError):
        lifecycle.start(
            lifecycle.NativeGrant(
                child.project,
                user,
                parent_assignment=child,
                execution_mandate=child.execution_mandate,
            ),
            StartTask(
                dataset=Cell.objects.get(pk=source["cell"]).dataset_id,
                objective="Prepare development data",
                request_key="after-parent-change",
            ),
        )
    assert not child.workshop_tasks.exists()


def test_observation_restriction_supersedes_pending_scientific_control_without_stopping_trial(
    settings, tmp_path
):
    campaign, execution = active_campaign(settings, tmp_path)
    decision = training_campaign_agent.accept(
        training_campaign_agent.claim(campaign), control_decision(campaign, execution), {}
    )
    observer = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="observe-command",
        objective="Observe existing training",
        task={"deliverable": "Report"},
        budget={},
        execution_mandate=execution_mandates.admission(authority="observe"),
    )
    campaign.research_assignment = observer
    campaign.specification["supervision"]["authority"] = "observe"
    campaign.save(update_fields=["research_assignment", "specification"])
    assert training_execution.pending_controls(execution) == []
    execution.refresh_from_db()
    command = execution.controls.get(pk=decision.result["control_id"])
    assert command.state == "superseded"
    assert command.receipt["not_applied"] == "scientific_authority_unavailable"
    assert execution.state == "running" and not execution.controls.filter(operation="stop").exists()


@pytest.mark.parametrize("revocation", ["user", "project"])
def test_retained_related_objects_do_not_preserve_revoked_execution_authority(
    settings, tmp_path, revocation
):
    campaign, _ = active_campaign(settings, tmp_path)
    owner = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key="cached-principal",
        objective="Inspect retained evidence",
        task={"deliverable": "Report"},
        budget={},
    )
    assert campaign.created_by.is_active and owner.created_by.is_active
    assert campaign.project.is_active and owner.project.is_active
    if revocation == "user":
        User.objects.filter(pk=owner.created_by_id).update(is_active=False)
    else:
        Project.objects.filter(pk=owner.project_id).update(is_active=False)
    with pytest.raises(InputValidationError):
        execution_mandates.require(owner, "read")
    with pytest.raises(InputValidationError):
        training_campaigns.validate_principal(campaign)
