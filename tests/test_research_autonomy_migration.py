import json
from copy import deepcopy
from datetime import timedelta
from io import StringIO

import pytest
from django.apps import apps as runtime_apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from test_experiment_native import imported_investigation
from test_research_triggers import mcp_configure

from overbae.core.errors import InputValidationError
from overbae.migration_support.research_authority import classify, fingerprint
from overbae.models import ResearchAssignment as RuntimeAssignment
from overbae.models import ResearchExperiment as RuntimeExperiment
from overbae.models import ResearchExperimentTrigger, ResearchTriggerFire, ResearchTriggerMutation
from overbae.models import User as RuntimeUser
from overbae.services import execution_mandates, research, research_triggers
from overbae.services.mcp.errors import MCPError
from overbae.services.workshop_agent import agent as workshop_agent
from overbae.services.workshop_agent import lifecycle
from overbae.services.workshop_agent.contracts import StartTask
from tests.migration_replay import PriorBranchLoader, scratch_database

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("recovery")]

PARENT = ("overbae", "0092_span_response_identity")
TARGET = ("overbae", "0096_research_trigger_scans")


def historical(apps, *, roots=1):
    def model(name):
        return apps.get_model("overbae", name)

    user = model("User").objects.create(
        email="migration@example.com", clerk_user_id="migration-user"
    )
    project = model("Project").objects.create(name="Retained", slug="retained")
    model("ProjectMembership").objects.create(project=project, user=user)
    dataset = model("Dataset").objects.create(project=project, name="Frozen source", intent="train")
    cell = model("Cell").objects.create(
        dataset=dataset, position=0, state="ok", fingerprint="a" * 64
    )
    context = model("ContextSnapshot").objects.create(
        project=project,
        request_key="snapshot",
        request_fingerprint="b" * 64,
        purpose="research",
        roots=[f"cell:{cell.pk}"],
        manifest={
            "nodes": [
                {
                    "reference": f"cell:{cell.pk}",
                    "fingerprint": "graph-only",
                    "facts": {"fingerprint": cell.fingerprint},
                }
            ]
        },
        fingerprint="c" * 64,
    )
    experiment = model("ResearchExperiment").objects.create(
        project=project,
        created_by=user,
        request_key="experiment",
        fingerprint="d" * 64,
        name="Retained experiment",
        objective="Compare outcomes",
        version=1,
    )
    revision = model("ResearchExperimentRevision").objects.create(
        experiment=experiment,
        number=1,
        document={
            "nodes": [
                {
                    "id": "data",
                    "kind": "data",
                    "config": {"cell": str(cell.pk), "fingerprint": cell.fingerprint},
                }
            ],
            "edges": [],
            "outputs": {},
        },
        fingerprint="e" * 64,
        request_key="revision",
    )
    assignment = model("ResearchAssignment").objects.create(
        project=project,
        created_by=user,
        context=context,
        experiment_revision=revision,
        request_key="retained-assignment",
        fingerprint="f" * 64,
        specification={
            "context_roots": [f"cell:{cell.pk}"],
            "constraints": {"fixed": True},
            "task": {},
            "budget": {"max_model_calls": 10},
        },
        state="completed",
        deadline=timezone.now() + timedelta(hours=1),
    )
    agents = [
        model("ResearchAgent").objects.create(
            assignment=assignment,
            request_key=f"owner-{i}",
            fingerprint=str(i) * 64,
            task="Retain",
            model="fake",
            role="lead",
            state="completed",
        )
        for i in range(roots)
    ]
    campaign = model("TrainingCampaign").objects.create(
        project=project,
        created_by=user,
        research_assignment=assignment,
        context=context,
        request_key="historical-direct",
        fingerprint="1" * 64,
        specification={
            "inputs": {"train": {"cell": str(cell.pk), "fingerprint": cell.fingerprint}},
            "budget": {"max_decisions": 1},
            "fixed_recipe": {"learning_rate": 0.001},
        },
        runtime={
            "app": "retained-release",
            "environment": "retained-environment",
            "fingerprint": "2" * 64,
        },
        state="stopped",
        deadline=assignment.deadline,
    )
    settings = {
        "kind": "schedule",
        "instruction": "Inspect measurements",
        "every_hours": 6,
        "max_sends": 3,
        "capability": None,
        "threshold": None,
    }
    trigger = model("ResearchExperimentTrigger").objects.create(
        experiment=experiment,
        created_by=user,
        request_key="k" * 120,
        fingerprint=fingerprint(settings),
        next_at=timezone.now() + timedelta(hours=6),
        sends=1,
        **settings,
    )
    return {
        "assignment": assignment,
        "campaign": campaign,
        "trigger": trigger,
        "context": context,
        "cell": cell,
        "agents": agents,
        "settings": settings,
    }


@pytest.mark.parametrize("source_shape", ["single", "repeated", "parameter", "nested_parameter"])
def test_historical_authority_preserves_identity_and_replays_disabled_trigger(
    django_db_blocker, source_shape
):
    with scratch_database(django_db_blocker) as connection:
        executor = MigrationExecutor(connection)
        executor.migrate([PARENT])
        old = executor.loader.project_state([PARENT]).apps
        records = historical(old)
        revision = records["assignment"].experiment_revision
        if source_shape == "repeated":
            revision.document["nodes"].append(
                {**deepcopy(revision.document["nodes"][0]), "id": "same-source"}
            )
        elif source_shape == "parameter":
            revision.document["nodes"][0]["config"] = {"$parameter": "source"}
        elif source_shape == "nested_parameter":
            revision.document["nodes"][0]["config"] = {
                "cell": {"$parameter": "source_cell"},
                "fingerprint": {"$parameter": "source_pin"},
            }
        revision.save(update_fields=["document"])
        prior_runtime = records["campaign"].runtime
        prior_specification = records["assignment"].specification
        executor = MigrationExecutor(connection)
        executor.migrate([TARGET])
        apps = executor.loader.project_state([TARGET]).apps
        assignment = apps.get_model("overbae", "ResearchAssignment").objects.get(
            pk=records["assignment"].pk
        )
        campaign = apps.get_model("overbae", "TrainingCampaign").objects.get(
            pk=records["campaign"].pk
        )
        trigger = apps.get_model("overbae", "ResearchExperimentTrigger").objects.get(
            pk=records["trigger"].pk
        )
        assert assignment.state == "completed" and assignment.specification == prior_specification
        assert assignment.fingerprint == "f" * 64
        assert assignment.execution_mandate["sources"][0]["fingerprint"] == "a" * 64
        assert assignment.execution_mandate["constraints"]["historical_no_resume"]
        assert campaign.runtime == prior_runtime and campaign.state == "stopped"
        assert (
            campaign.decision_owner == "research"
            and campaign.decision_agent_id == records["agents"][0].pk
        )
        assert campaign.specification["budget"] == {"max_decisions": 1}
        assert (
            trigger.enabled is False
            and trigger.note == "mandate_update_required"
            and trigger.sends == 1
        )
        receipt = apps.get_model("overbae", "ResearchTriggerMutation").objects.get(trigger=trigger)
        assert (
            receipt.request_key == "k" * 120
            and receipt.fingerprint == records["trigger"].fingerprint
        )
        assert (
            receipt.canonical_input == records["settings"] and receipt.response["enabled"] is False
        )
        assert apps.get_model("overbae", "ResearchEvent").objects.count() == 0


@pytest.mark.parametrize("roots", [0, 2])
def test_ambiguous_direct_owner_aborts_all_backfill_writes(django_db_blocker, roots):
    with scratch_database(django_db_blocker) as connection:
        executor = MigrationExecutor(connection)
        executor.migrate([PARENT])
        records = historical(executor.loader.project_state([PARENT]).apps, roots=roots)
        executor = MigrationExecutor(connection)
        with pytest.raises(RuntimeError, match="direct_campaign_requires_unique_root"):
            executor.migrate([TARGET])
        apps = executor.loader.project_state(
            [("overbae", "0093_research_execution_authority")]
        ).apps
        assignment = apps.get_model("overbae", "ResearchAssignment").objects.get(
            pk=records["assignment"].pk
        )
        assert assignment.execution_mandate == {} and assignment.state == "completed"
        assert (
            apps.get_model("overbae", "TrainingCampaign")
            .objects.get(pk=records["campaign"].pk)
            .runtime
            == records["campaign"].runtime
        )


ADDITIVE = ("overbae", "0093_research_execution_authority")


def migrate_apps(connection, target):
    executor = MigrationExecutor(connection)
    executor.loader = PriorBranchLoader(connection)
    executor.migrate([target])
    return executor.loader.project_state([target]).apps


def retained_flow(apps, records, kinds):
    assignment = records["assignment"]
    document = {
        "nodes": [{"id": f"node-{index}", "kind": kind} for index, kind in enumerate(kinds)],
        "edges": [],
        "outputs": {},
    }
    assignment.state = "running"
    assignment.save(update_fields=["state"])
    execution = apps.get_model("overbae", "ExperimentExecution").objects.create(
        assignment_id=assignment.pk,
        revision_id=assignment.experiment_revision_id,
        document=document,
        fingerprint=fingerprint(document),
    )
    return execution


def retained_mandate(records, *, families=("read", "author", "prepare")):
    assignment = records["assignment"]
    return execution_mandates.normalize(
        {
            "authority": "act",
            "families": list(families),
            "experiment": str(assignment.experiment_revision.experiment_id),
            "sources": [
                {
                    "kind": "cell",
                    "id": str(records["cell"].pk),
                    "fingerprint": records["cell"].fingerprint,
                    "descendants": True,
                }
            ],
            "constraints": assignment.specification["constraints"],
        }
    )


def operator_mapping(records, mandate, *, campaign=False):
    row = records["campaign"] if campaign else records["assignment"]
    return {
        "entity_type": "campaign" if campaign else "assignment",
        "entity": str(row.pk),
        "expected_fingerprint": row.fingerprint,
        "mandate": mandate,
    }


@pytest.mark.parametrize("kind", ["verify_deployment", "performance"])
def test_retained_serving_stage_keeps_runtime_authority(django_db_blocker, kind):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        execution = retained_flow(apps, records, [kind])
        migrate_apps(connection, TARGET)
        assignment = RuntimeAssignment.objects.get(pk=records["assignment"].pk)
        execution_mandates.require_flow(assignment.execution_mandate, execution.document)
        assert execution_mandates.require(assignment, "serve")["authority"] == "act"


def test_repeated_historical_roots_remain_executable(django_db_blocker):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        assignment = records["assignment"]
        assignment.specification["context_roots"] *= 2
        assignment.save(update_fields=["specification"])
        retained_flow(apps, records, ["transform"])
        migrate_apps(connection, TARGET)
        assignment = RuntimeAssignment.objects.get(pk=assignment.pk)
        mandate = execution_mandates.require(assignment, "prepare")
        assert len(mandate["sources"]) == 1
        assert mandate["sources"][0]["id"] == str(records["cell"].pk)


def test_operator_mapping_dry_run_and_identical_retry_are_idempotent(
    django_db_blocker,
    tmp_path,
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        assignment = records["assignment"]
        assignment.state = "running"
        assignment.save(update_fields=["state"])
        apps = migrate_apps(connection, ADDITIVE)
        events = apps.get_model("overbae", "ResearchEvent").objects
        mandate = retained_mandate(records)
        path = tmp_path / "assignment-mapping.json"
        path.write_text(json.dumps([operator_mapping(records, mandate)]))
        arguments = {
            "mapping": str(path),
            "operator": str(assignment.created_by_id),
            "stdout": StringIO(),
        }
        call_command("research_autonomy_preflight", **arguments)
        assert not events.filter(kind="authority_preflight").exists()
        call_command("research_autonomy_preflight", apply_mapping=True, **arguments)
        call_command("research_autonomy_preflight", apply_mapping=True, **arguments)
        assert events.filter(kind="authority_preflight").count() == 1
        migrate_apps(connection, TARGET)
        saved = RuntimeAssignment.objects.get(pk=assignment.pk)
        assert execution_mandates.require(saved, "prepare") == mandate
        assert saved.fingerprint == assignment.fingerprint


@pytest.mark.parametrize("corruption", ["expected_fingerprint", "mapping_fingerprint"])
def test_tampered_mapping_aborts_backfill_atomically(django_db_blocker, corruption):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        assignment = records["assignment"]
        assignment.state = "running"
        assignment.save(update_fields=["state"])
        apps = migrate_apps(connection, ADDITIVE)
        payload = {
            "entity": str(assignment.pk),
            "expected_fingerprint": assignment.fingerprint,
            "mandate": retained_mandate(records),
            "operator": str(assignment.created_by_id),
        }
        if corruption == "expected_fingerprint":
            payload["expected_fingerprint"] = "0" * 64
        payload["mapping_fingerprint"] = fingerprint(payload)
        if corruption == "mapping_fingerprint":
            payload["mapping_fingerprint"] = "0" * 64
        apps.get_model("overbae", "ResearchEvent").objects.create(
            assignment_id=assignment.pk,
            kind="authority_preflight",
            payload=payload,
        )
        with pytest.raises(RuntimeError, match="stale_or_conflicting_preflight_mapping"):
            migrate_apps(connection, TARGET)
        saved = apps.get_model("overbae", "ResearchAssignment").objects.get(pk=assignment.pk)
        campaign = apps.get_model("overbae", "TrainingCampaign").objects.get(
            pk=records["campaign"].pk,
        )
        assert saved.execution_mandate == {}
        assert "supervision" not in campaign.specification


def test_unknown_campaign_controls_fail_without_committing_mapping(
    django_db_blocker,
    tmp_path,
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        campaign = records["campaign"]
        campaign.state = "running"
        campaign.research_assignment_id = None
        campaign.save(update_fields=["state", "research_assignment"])
        apps = migrate_apps(connection, ADDITIVE)
        report = StringIO()
        with pytest.raises(CommandError, match="retained authority issues"):
            call_command("research_autonomy_preflight", stdout=report)
        assert any(
            issue["reason"] == "active_campaign_controls_mapping_required"
            for issue in json.loads(report.getvalue())["issues"]
        )
        mandate = execution_mandates.normalize(
            {
                "authority": "act",
                "families": ["read", "train"],
                "constraints": {"training_controls": ["invented_control"]},
            }
        )
        path = tmp_path / "campaign-mapping.json"
        path.write_text(json.dumps([operator_mapping(records, mandate, campaign=True)]))
        with pytest.raises(CommandError, match="invalid_campaign_controls"):
            call_command(
                "research_autonomy_preflight",
                mapping=str(path),
                apply_mapping=True,
                operator=str(campaign.created_by_id),
                stdout=StringIO(),
            )
        saved = apps.get_model("overbae", "TrainingCampaign").objects.get(pk=campaign.pk)
        assert saved.authority_preflight == {}
        assert "supervision" not in saved.specification


def retained_workshop(apps, records, *, corruption=None):
    assignment, cell = records["assignment"], records["cell"]
    action = apps.get_model("overbae", "ResearchAction").objects.create(
        agent_id=records["agents"][0].pk,
        request_key="prepare",
        fingerprint="8" * 64,
        tool="workshop",
        arguments={"operation": "prepare"},
        state="completed",
    )
    working = {"cell": str(cell.pk), "fingerprint": cell.fingerprint}
    context = [deepcopy(working)]
    if corruption == "working_pin":
        working["fingerprint"] = "9" * 64
    if corruption == "context_scope":
        other = apps.get_model("overbae", "Cell").objects.create(
            dataset_id=cell.dataset_id,
            position=1,
            state="ok",
            fingerprint="9" * 64,
        )
        context.append({"cell": str(other.pk), "fingerprint": other.fingerprint})
    if corruption == "parent":
        action.tool = "training"
        action.save(update_fields=["tool"])
    task = apps.get_model("overbae", "WorkshopTask").objects.create(
        project_id=assignment.project_id,
        dataset_id=cell.dataset_id,
        created_by_id=assignment.created_by_id,
        request_key=f"research:{action.pk}",
        fingerprint="7" * 64,
        objective="Prepare retained input",
        state="running",
        context_sources=context,
    )
    apps.get_model("overbae", "WorkshopAction").objects.create(
        task_id=task.pk,
        sequence=0,
        name="prepare_workshop_environment",
        fingerprint="6" * 64,
        state="completed",
        receipt={"input": working},
    )
    return task


def test_workshop_retains_parent_and_pinned_working_input(django_db_blocker):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        retained_flow(apps, records, ["transform"])
        task = retained_workshop(apps, records)
        apps = migrate_apps(connection, TARGET)
        saved = apps.get_model("overbae", "WorkshopTask").objects.get(pk=task.pk)
        assert saved.parent_assignment_id == records["assignment"].pk
        assert saved.execution_mandate == retained_mandate(records)
        assert execution_mandates.normalize(saved.execution_mandate) == saved.execution_mandate


@pytest.mark.parametrize("provider", ["unknown", "acknowledged", "confirmed_exit"])
def test_qualification_backfill_requires_workshop_provider_settlement(django_db_blocker, provider):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        assignment = records["assignment"]
        assignment.result = {"selection_locked": timezone.now().isoformat()}
        assignment.save(update_fields=["result"])
        task = retained_workshop(apps, records)
        task.state = "completed"
        task.workspace = {"name": "retained-workspace", "creation_started": True}
        if provider != "unknown":
            task.workspace["sandbox"] = "retained-provider"
        if provider == "confirmed_exit":
            task.workspace["stopped_at"] = timezone.now().isoformat()
            task.workspace["exit_code"] = 0
        task.save(update_fields=["state", "workspace"])
        if provider == "confirmed_exit":
            apps = migrate_apps(connection, TARGET)
            saved = apps.get_model("overbae", "ResearchExperiment").objects.get(
                pk=assignment.experiment_revision.experiment_id
            )
            assert saved.scientific_lock
        else:
            with pytest.raises(RuntimeError, match="qualification_overlaps_workshop"):
                migrate_apps(connection, TARGET)
            apps = MigrationExecutor(connection).loader.project_state([ADDITIVE]).apps
            saved = apps.get_model("overbae", "ResearchAssignment").objects.get(pk=assignment.pk)
            child = apps.get_model("overbae", "WorkshopTask").objects.get(pk=task.pk)
            assert saved.execution_mandate == {} and child.execution_mandate == {}
            assert child.parent_assignment_id is None
            assert child.workspace == task.workspace


@pytest.mark.parametrize(
    ("corruption", "reason"),
    [
        ("parent", "invalid_workshop_delegation"),
        ("working_pin", "missing_workshop_working_source"),
        ("context_scope", "workshop_broadens_parent_sources"),
    ],
)
def test_workshop_provenance_failure_aborts_all_authority_writes(
    django_db_blocker,
    corruption,
    reason,
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        retained_flow(apps, records, ["transform"])
        task = retained_workshop(apps, records, corruption=corruption)
        with pytest.raises(RuntimeError, match=reason):
            migrate_apps(connection, TARGET)
        apps = MigrationExecutor(connection).loader.project_state([ADDITIVE]).apps
        saved = apps.get_model("overbae", "WorkshopTask").objects.get(pk=task.pk)
        assignment = apps.get_model("overbae", "ResearchAssignment").objects.get(
            pk=records["assignment"].pk,
        )
        assert saved.execution_mandate == {} and saved.parent_assignment_id is None
        assert assignment.execution_mandate == {}


def test_historical_trigger_create_replays_and_changed_payload_conflicts(django_db_blocker):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        apps = migrate_apps(connection, TARGET)
        experiment = RuntimeExperiment.objects.get(pk=records["trigger"].experiment_id)
        user = RuntimeUser.objects.get(pk=records["assignment"].created_by_id)
        settings = records["settings"]
        request_key = records["trigger"].request_key
        first = research_triggers.create(experiment, user, request_key=request_key, **settings)
        second = research_triggers.create(experiment, user, request_key=request_key, **settings)
        assert first == second and first["enabled"] is False and first["sends"] == 1
        with pytest.raises(research_triggers.TriggerError) as error:
            research_triggers.create(
                experiment,
                user,
                request_key=request_key,
                **{**settings, "instruction": "Changed request"},
            )
        assert error.value.code == "request_key_conflict"
        assert apps.get_model("overbae", "ResearchTriggerMutation").objects.count() == 1
        assert apps.get_model("overbae", "ResearchTriggerFire").objects.count() == 0
        assert apps.get_model("overbae", "ResearchAssignment").objects.count() == 1


def test_stopping_flow_keeps_unknown_provider_acknowledgement(django_db_blocker):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        assignment, campaign, cell = (
            records["assignment"],
            records["campaign"],
            records["cell"],
        )
        execution = retained_flow(apps, records, ["train"])
        assignment.state = "completed"
        assignment.save(update_fields=["state"])
        action = apps.get_model("overbae", "ResearchAction").objects.create(
            agent_id=records["agents"][0].pk,
            request_key="saved-training-admission",
            fingerprint="3" * 64,
            tool="training",
            arguments={"operation": "create"},
            experiment_revision_id=assignment.experiment_revision_id,
            experiment_node="node-0",
            state="unknown",
            result={"campaign": str(campaign.pk)},
        )
        scope = apps.get_model("overbae", "ExperimentScope").objects.create(
            execution_id=execution.pk,
            document=execution.document,
        )
        apps.get_model("overbae", "ExperimentNodeExecution").objects.create(
            execution_id=execution.pk,
            scope_id=scope.pk,
            node="node-0",
            identity="3" * 64,
            state="waiting",
            action_id=action.pk,
        )
        campaign.request_key = f"research:{action.pk}"
        campaign.state = "stopping"
        campaign.save(update_fields=["request_key", "state"])
        submission = {"state": "unknown", "call_id": "retained-provider-call"}
        job = apps.get_model("overbae", "FinetuningJob").objects.create(
            project_id=assignment.project_id,
            dataset_id=cell.dataset_id,
            cell_id=cell.pk,
            triggered_by_id=assignment.created_by_id,
            base_model="retained-model",
            provider="modal",
            status="submission_unknown",
            provider_submission=submission,
        )
        apps.get_model("overbae", "TrainingTrial").objects.create(
            campaign_id=campaign.pk,
            job_id=job.pk,
            request_key="retained-trial",
            fingerprint="4" * 64,
            proposal={},
            reservation_usd=0,
        )
        program = apps.get_model("overbae", "TrainingProgram").objects.create(
            project_id=assignment.project_id,
            context_id=assignment.context_id,
            fingerprint="5" * 64,
            files={},
            manifest={"runtime": campaign.runtime, "controls": ["stop"]},
        )
        provider_execution = apps.get_model("overbae", "TrainingExecution").objects.create(
            job_id=job.pk,
            program_id=program.pk,
            context_id=assignment.context_id,
            generation=1,
            request_key="retained-execution",
            request_fingerprint="6" * 64,
            state="submission_unknown",
            qualification={},
            limits={},
            configuration={},
            provider_id="retained-provider-call",
            submission=submission,
        )
        before_job = deepcopy(job.provider_submission)
        before_submission = deepcopy(provider_execution.submission)
        apps = migrate_apps(connection, TARGET)
        saved_campaign = apps.get_model("overbae", "TrainingCampaign").objects.get(pk=campaign.pk)
        saved_job = apps.get_model("overbae", "FinetuningJob").objects.get(pk=job.pk)
        saved_execution = apps.get_model("overbae", "TrainingExecution").objects.get(
            pk=provider_execution.pk,
        )
        saved_action = apps.get_model("overbae", "ResearchAction").objects.get(pk=action.pk)
        assert saved_campaign.state == "stopping" and saved_campaign.decision_owner == "planner"
        assert (
            saved_job.status == "submission_unknown" and saved_job.provider_submission == before_job
        )
        assert saved_execution.state == "submission_unknown"
        assert saved_execution.submission == before_submission
        assert saved_execution.provider_id == "retained-provider-call"
        assert saved_action.state == "unknown"
        assert apps.get_model("overbae", "TrainingExecution").objects.count() == 1
        assert apps.get_model("overbae", "TrainingTrial").objects.count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
def test_mcp_replays_migrated_six_field_create_with_original_long_key(django_db_blocker):
    with scratch_database(django_db_blocker) as connection:
        old = migrate_apps(connection, PARENT)
        records = historical(old)
        migrate_apps(connection, TARGET)
        experiment = RuntimeExperiment.objects.get(pk=records["trigger"].experiment_id)
        user = RuntimeUser.objects.get(pk=records["assignment"].created_by_id)
        wire = {"request_key": records["trigger"].request_key, **records["settings"]}
        first = mcp_configure(experiment, user, payload=wire)
        assert first["enabled"] is False
        assert first["note"] == "mandate_update_required"
        assert first["sends"] == 1
        trigger = ResearchExperimentTrigger.objects.get(pk=first["id"])
        updated = {
            **records["settings"],
            "target": "investigate",
            "configuration": {
                "mandate": deepcopy(trigger.configuration["mandate"]),
                "budget": {"max_seconds": 600},
            },
        }
        research_triggers.update(
            experiment, user, trigger.pk, request_key="reconfigure", expected_version=1, **updated
        )
        assert mcp_configure(experiment, user, payload=wire) == first
        for changed in ({"instruction": "Different request"}, {"unexpected": True}):
            with pytest.raises(MCPError) as error:
                mcp_configure(experiment, user, payload={**wire, **changed})
            assert error.value.data.code == "request_key_conflict"
        trigger.refresh_from_db()
        assert trigger.enabled and trigger.version == 2
        assert ResearchTriggerMutation.objects.filter(trigger=trigger).count() == 2
        assert not ResearchTriggerFire.objects.filter(trigger=trigger).exists()


@pytest.mark.parametrize("with_final", [False, True])
def test_active_direct_campaign_retains_only_its_admitted_qualification(
    django_db_blocker, with_final
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        owner, campaign, root = records["assignment"], records["campaign"], records["agents"][0]
        owner.state = "running"
        owner.save(update_fields=["state"])
        root.state = "ready"
        root.save(update_fields=["state"])
        action = apps.get_model("overbae", "ResearchAction").objects.create(
            agent=root,
            request_key="admitted-campaign",
            fingerprint="7" * 64,
            tool="training",
            arguments={"operation": "create"},
            state="completed",
            result={"campaign": str(campaign.pk)},
        )
        campaign.request_key = f"research:{action.pk}"
        campaign.state = "selected"
        if with_final:
            campaign.final_cell = apps.get_model("overbae", "Cell").objects.create(
                dataset=records["cell"].dataset, position=1, state="ok", fingerprint="8" * 64
            )
        campaign.save(update_fields=["request_key", "state", "final_cell"])
        retained = (
            owner.fingerprint,
            campaign.fingerprint,
            deepcopy(campaign.specification),
            campaign.final_cell_id,
        )
        apps = migrate_apps(connection, TARGET)
        migrated = RuntimeAssignment.objects.get(pk=owner.pk)
        if with_final:
            assert execution_mandates.require(migrated, "qualify")["authority"] == "act"
        else:
            with pytest.raises(InputValidationError):
                execution_mandates.require(migrated, "qualify")
        current = apps.get_model("overbae", "TrainingCampaign").objects.get(pk=campaign.pk)
        assert migrated.execution_mandate["constraints"]["campaigns_only"]
        assert [
            source["id"]
            for source in migrated.execution_mandate["sources"]
            if source["kind"] == "campaign"
        ] == [str(campaign.pk)]
        assert (
            migrated.fingerprint,
            current.fingerprint,
            {key: value for key, value in current.specification.items() if key != "supervision"},
            current.final_cell_id,
        ) == retained
        assert current.evaluation_id is None and current.state == "selected"


def retained_attachment(apps, task, cell, **changes):
    return apps.get_model("overbae", "WorkshopChatEvent").objects.create(
        task_id=task.pk,
        key="user:attached-source",
        message={
            "role": "user",
            "text": "Use this version",
            "cells": [
                {
                    "id": str(cell.pk),
                    "dataset": str(cell.dataset_id),
                    "fingerprint": cell.fingerprint,
                    **changes,
                }
            ],
        },
    )


@pytest.mark.parametrize("state", ["running", "paused", "blocked"])
@pytest.mark.parametrize("delegated", [False, True])
def test_workshop_migration_preserves_attachments_within_retained_authority(
    django_db_blocker, state, delegated
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        retained_flow(apps, records, ["transform"])
        task = retained_workshop(apps, records)
        task.state = state
        if not delegated:
            task.request_key = "independently-admitted"
        task.save(update_fields=["state", "request_key"])
        other_dataset = apps.get_model("overbae", "Dataset").objects.create(
            project_id=task.project_id, name="Attached", intent="train"
        )
        attached = apps.get_model("overbae", "Cell").objects.create(
            dataset=other_dataset, position=0, state="ok", fingerprint="9" * 64
        )
        event = retained_attachment(apps, task, attached)
        if delegated:
            with pytest.raises(RuntimeError, match="workshop_broadens_parent_sources"):
                migrate_apps(connection, TARGET)
            apps = MigrationExecutor(connection).loader.project_state([ADDITIVE]).apps
            saved = apps.get_model("overbae", "WorkshopTask").objects.get(pk=task.pk)
            assert saved.execution_mandate == {} and saved.parent_assignment_id is None
            assert (
                apps.get_model("overbae", "ResearchAssignment")
                .objects.get(pk=records["assignment"].pk)
                .execution_mandate
                == {}
            )
        else:
            apps = migrate_apps(connection, TARGET)
            saved = apps.get_model("overbae", "WorkshopTask").objects.get(pk=task.pk)
            assert saved.parent_assignment_id is None
            assert {
                "kind": "cell",
                "id": str(attached.pk),
                "fingerprint": attached.fingerprint,
                "descendants": True,
            } in saved.execution_mandate["sources"]
            assert saved.mandate_fingerprint == fingerprint(saved.execution_mandate)
        assert (
            apps.get_model("overbae", "WorkshopChatEvent").objects.get(pk=event.pk).message
            == event.message
        )


@pytest.mark.parametrize("corruption", ["fingerprint", "missing", "dataset", "malformed"])
def test_workshop_attachment_integrity_failure_aborts_authority_migration(
    django_db_blocker, corruption
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        task = retained_workshop(apps, records)
        task.request_key = "independent"
        task.save(update_fields=["request_key"])
        changes = {
            "fingerprint": {"fingerprint": "0" * 64},
            "missing": {"id": "00000000-0000-0000-0000-000000000001"},
            "dataset": {"dataset": "00000000-0000-0000-0000-000000000001"},
            "malformed": {"id": "not-an-identifier"},
        }[corruption]
        retained_attachment(apps, task, records["cell"], **changes)
        with pytest.raises(RuntimeError, match="invalid_workshop_chat_source"):
            migrate_apps(connection, TARGET)
        apps = MigrationExecutor(connection).loader.project_state([ADDITIVE]).apps
        assert (
            apps.get_model("overbae", "WorkshopTask").objects.get(pk=task.pk).execution_mandate
            == {}
        )
        assert (
            apps.get_model("overbae", "ResearchAssignment")
            .objects.get(pk=records["assignment"].pk)
            .execution_mandate
            == {}
        )


def historical_preparation(apps, records, state, remote_id, report):
    prep = apps.get_model("overbae", "TrainingPreparation").objects.create(
        cell_id=records["cell"].pk,
        state=state,
        remote_id=remote_id,
        report=report,
        signature="f" * 64,
        config={},
        deadline=timezone.now() + timedelta(hours=1),
    )
    job = apps.get_model("overbae", "FinetuningJob").objects.create(
        project_id=records["assignment"].project_id,
        dataset_id=records["cell"].dataset_id,
        cell_id=records["cell"].pk,
        triggered_by_id=records["assignment"].created_by_id,
        base_model="retained-model",
        provider="modal",
        status="cancelled",
        preparation=prep,
    )
    apps.get_model("overbae", "TrainingTrial").objects.create(
        campaign_id=records["campaign"].pk,
        job=job,
        request_key="retained-preparation",
        fingerprint="4" * 64,
        proposal={},
        reservation_usd=0,
    )
    return prep


@pytest.mark.parametrize(
    ("state", "remote_id", "report", "unresolved"),
    [
        ("starting", "", {}, True),
        ("running", "fc-retained", {}, True),
        ("failed", "", {}, True),
        ("failed", "fc-retained", {"retryable": True}, True),
        ("ready", "fc-retained", {"ready": True}, False),
        ("incompatible", "fc-retained", {"ready": False}, False),
        (
            "failed",
            "fc-retained",
            {
                "ready": False,
                "error_code": "invalid_report",
                "retryable": True,
                "error": "Invalid worker report",
            },
            False,
        ),
    ],
)
def test_qualification_cutover_retains_preparation_provider_uncertainty(
    django_db_blocker, state, remote_id, report, unresolved
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        assignment = records["assignment"]
        assignment.result = {"selection_locked": timezone.now().isoformat()}
        assignment.save(update_fields=["result"])
        prep = historical_preparation(apps, records, state, remote_id, report)
        if unresolved:
            with pytest.raises(RuntimeError, match="qualification_overlaps_training_preparation"):
                migrate_apps(connection, TARGET)
            apps = MigrationExecutor(connection).loader.project_state([ADDITIVE]).apps
            assert (
                apps.get_model("overbae", "ResearchAssignment")
                .objects.get(pk=assignment.pk)
                .execution_mandate
                == {}
            )
        else:
            apps = migrate_apps(connection, TARGET)
        saved = apps.get_model("overbae", "TrainingPreparation").objects.get(pk=prep.pk)
        assert (saved.state, saved.remote_id, saved.report) == (state, remote_id, report)


@pytest.mark.parametrize(
    ("state", "remote_id", "report", "unresolved"),
    [
        ("queued", "", {}, False),
        ("starting", "", {}, True),
        ("failed", "", {}, True),
        ("failed", "fc-retained", {"retryable": True}, True),
        ("ready", "fc-retained", {"ready": True}, False),
        (
            "failed",
            "fc-retained",
            {
                "ready": False,
                "error_code": "invalid_report",
                "retryable": True,
                "error": "Invalid report",
            },
            False,
        ),
    ],
)
def test_preparation_migration_retains_ambiguous_receipts_without_changing_outcomes(
    django_db_blocker, state, remote_id, report, unresolved
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, ("overbae", "0097_offline_eval_criteria"))
        records = historical(apps)
        prep = historical_preparation(apps, records, state, remote_id, report)
        apps = migrate_apps(connection, ("overbae", "0098_preparation_submission_receipts"))
        saved = apps.get_model("overbae", "TrainingPreparation").objects.get(pk=prep.pk)
        assert (saved.state, saved.remote_id, saved.report, saved.touched_at) == (
            state,
            remote_id,
            report,
            prep.touched_at,
        )
        assert (
            bool(
                saved.submission.get("intent_at") and not saved.submission.get("exit_confirmed_at")
            )
            is unresolved
        )
        if unresolved:
            assert saved.submission["legacy"]["remote_id"] == remote_id
            assert (
                saved.submission["intent_timestamp_basis"]
                == "last_record_update_not_submission_time"
            )


@pytest.mark.parametrize("state", ["accepted", "running", "creation_unknown", "settled"])
def test_qualification_backfill_checks_completed_workspace_program_receipts(
    django_db_blocker, state
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        assignment, agent = records["assignment"], records["agents"][0]
        assignment.result = {"selection_locked": timezone.now().isoformat()}
        assignment.save(update_fields=["result"])
        agent.workspace = {"creation_started": True, "name": "retained-workspace"}
        if state == "settled":
            agent.workspace["stopped_at"] = timezone.now().isoformat()
        agent.save(update_fields=["workspace"])
        action = apps.get_model("overbae", "ResearchAction").objects.create(
            agent=agent,
            request_key="retained-python",
            fingerprint="1" * 64,
            tool="workspace",
            arguments={"operation": "python"},
            state="completed",
            result={"state": "completed" if state in {"settled", "creation_unknown"} else state},
        )
        if state != "settled":
            with pytest.raises(RuntimeError, match="qualification_overlaps_workspace"):
                migrate_apps(connection, TARGET)
            apps = MigrationExecutor(connection).loader.project_state([ADDITIVE]).apps
            assert (
                apps.get_model("overbae", "ResearchAssignment")
                .objects.get(pk=assignment.pk)
                .execution_mandate
                == {}
            )
        else:
            apps = migrate_apps(connection, TARGET)
        assert (
            apps.get_model("overbae", "ResearchAction").objects.get(pk=action.pk).result
            == action.result
        )
        assert (
            apps.get_model("overbae", "ResearchAgent").objects.get(pk=agent.pk).workspace
            == agent.workspace
        )


def test_forward_migration_adds_previously_omitted_workshop_attachment(django_db_blocker):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, ("overbae", "0097_offline_eval_criteria"))
        records = historical(apps)
        task = retained_workshop(apps, records)
        task.request_key, task.state = "independent", "completed"
        task.execution_mandate = retained_mandate(records)
        task.mandate_fingerprint = fingerprint(task.execution_mandate)
        task.save()
        attached = apps.get_model("overbae", "Cell").objects.create(
            dataset_id=records["cell"].dataset_id, position=1, state="ok", fingerprint="9" * 64
        )
        event = retained_attachment(apps, task, attached)
        apps = migrate_apps(connection, ("overbae", "0098_preparation_submission_receipts"))
        saved = apps.get_model("overbae", "WorkshopTask").objects.get(pk=task.pk)
        assert {
            "kind": "cell",
            "id": str(attached.pk),
            "fingerprint": attached.fingerprint,
            "descendants": True,
        } in saved.execution_mandate["sources"]
        assert saved.state == task.state and saved.parent_assignment_id is None
        assert saved.mandate_fingerprint == fingerprint(saved.execution_mandate)
        assert (
            apps.get_model("overbae", "WorkshopChatEvent").objects.get(pk=event.pk).message
            == event.message
        )


@pytest.mark.parametrize("settled", [False, True])
def test_forward_cutover_rejects_unsettled_publication_under_a_terminal_job(
    django_db_blocker, settled
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, ("overbae", "0097_offline_eval_criteria"))
        records = historical(apps)
        assignment = records["assignment"]
        assignment.result = {"selection_locked": timezone.now().isoformat()}
        assignment.save(update_fields=["result"])
        prep = historical_preparation(apps, records, "ready", "fc-prepared", {"ready": True})
        job = apps.get_model("overbae", "FinetuningJob").objects.get(preparation=prep)
        program = apps.get_model("overbae", "TrainingProgram").objects.create(
            project_id=assignment.project_id,
            context_id=assignment.context_id,
            fingerprint="5" * 64,
            files={},
            manifest={},
        )
        submission = {
            "exit_confirmed_at": timezone.now().isoformat(),
            "publication": {"state": "failed", "call_id": "fc-still-running"},
        }
        if settled:
            submission["publication"]["exit_confirmed_at"] = timezone.now().isoformat()
        execution = apps.get_model("overbae", "TrainingExecution").objects.create(
            job_id=job.pk,
            program_id=program.pk,
            context_id=assignment.context_id,
            generation=1,
            request_key="publication",
            request_fingerprint="6" * 64,
            state="succeeded",
            qualification={},
            limits={},
            configuration={},
            submission=submission,
        )
        if settled:
            apps = migrate_apps(connection, ("overbae", "0098_preparation_submission_receipts"))
        else:
            with pytest.raises(RuntimeError, match="qualification_overlaps_training_publication"):
                migrate_apps(connection, ("overbae", "0098_preparation_submission_receipts"))
        saved = apps.get_model("overbae", "TrainingExecution").objects.get(pk=execution.pk)
        assert saved.state == "succeeded" and saved.submission == submission
        assert (
            apps.get_model("overbae", "FinetuningJob").objects.get(pk=job.pk).status == "cancelled"
        )


@pytest.mark.parametrize("active", [True, False])
def test_legacy_import_without_source_descriptor_requires_readmission(django_db_blocker, active):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        assignment = records["assignment"]
        connector = apps.get_model("overbae", "ConnectorCredential").objects.create(
            project_id=assignment.project_id,
            connector_type="langfuse",
            name="Retained connector",
            base_url="https://cloud.langfuse.com",
        )
        execution = retained_flow(apps, records, ["ingest"])
        execution.document["nodes"][0]["operation"] = {
            "tool": "platform",
            "arguments": {"name": "import_traces", "arguments": {"connector": str(connector.pk)}},
        }
        execution.fingerprint = fingerprint(execution.document)
        execution.save(update_fields=["document", "fingerprint"])
        if active:
            with pytest.raises(RuntimeError, match="active_import_source_authority_required"):
                migrate_apps(connection, TARGET)
        else:
            assignment.state = "completed"
            assignment.save(update_fields=["state"])
            migrate_apps(connection, TARGET)
            saved = RuntimeAssignment.objects.get(pk=assignment.pk)
            assert saved.execution_mandate["constraints"]["historical_no_resume"]
            assert not any(
                item["kind"] == "connector" for item in saved.execution_mandate["sources"]
            )


def retained_import_workshop(fake_llm):
    run, child, cell, _, _ = imported_investigation(fake_llm)
    narrowed = execution_mandates.intersect(
        child.execution_mandate,
        execution_mandates.admission(
            roots=[f"cell:{cell.pk}"], families=["read", "author", "prepare"]
        ),
        parent_assignment=child,
    )
    action = research.claim(
        child.agents.get(parent__isnull=True),
        "prepare-import",
        "workshop",
        {"operation": "prepare", "cell": str(cell.pk)},
    )
    task = lifecycle.start(
        lifecycle.NativeGrant(
            child.project,
            child.created_by,
            parent_assignment=child,
            execution_mandate=narrowed,
        ),
        StartTask(
            dataset=cell.dataset_id,
            objective="Prepare imported source",
            request_key=f"research:{action.pk}",
        ),
    )
    assert workshop_agent.pinned(task)[0].pk == cell.pk
    return run, child, task


def test_current_preflight_preserves_admitted_import_and_workshop_mandates(fake_llm):
    run, child, task = retained_import_workshop(fake_llm)
    before = [
        (deepcopy(row.execution_mandate), row.mandate_fingerprint) for row in (run, child, task)
    ]
    changes, issues = classify(runtime_apps, "default")
    assert not issues
    identifiers = {str(run.pk), str(child.pk), str(task.pk)}
    assert not any(
        model in {"ResearchAssignment", "WorkshopTask"} and str(identifier) in identifiers
        for model, identifier, _ in changes
    )
    for row, retained in zip((run, child, task), before, strict=True):
        row.refresh_from_db()
        assert (row.execution_mandate, row.mandate_fingerprint) == retained
    assert task.parent_assignment_id == child.pk


@pytest.mark.parametrize("entity", ["assignment", "workshop"])
def test_current_preflight_refuses_source_changes_with_stale_mandate_fingerprint(fake_llm, entity):
    run, _, task = retained_import_workshop(fake_llm)
    row = run if entity == "assignment" else task
    changed = deepcopy(row.execution_mandate)
    changed["sources"][0]["fingerprint"] = "f" * 64
    type(row).objects.filter(pk=row.pk).update(execution_mandate=changed)
    changes, issues = classify(runtime_apps, "default")
    assert {"entity": str(row.pk), "reason": "invalid_retained_mandate_fingerprint"} in issues
    assert not any(str(identifier) == str(row.pk) for _, identifier, _ in changes)


def test_current_preflight_refuses_changed_workshop_parent_despite_intact_mandate(fake_llm):
    run, child, task = retained_import_workshop(fake_llm)
    type(task).objects.filter(pk=task.pk).update(parent_assignment=run)
    _, issues = classify(runtime_apps, "default")
    assert {"entity": str(task.pk), "reason": "invalid_workshop_delegation"} in issues
    task.refresh_from_db()
    assert task.parent_assignment_id != child.pk


def preparation_repair_request(prep, tmp_path, *, outcome="accepted", provider_id="fc-original"):
    inspected = StringIO()
    call_command(
        "research_autonomy_preflight", reconcile_preparation=str(prep.pk), stdout=inspected
    )
    receipt = {
        "binding": json.loads(inspected.getvalue())["binding"],
        "outcome": outcome,
        "provider_id": provider_id,
        "source": "Provider creation audit record",
        "evidence": {"creation": "accepted" if provider_id else "rejected before dispatch"},
    }
    path = tmp_path / "preparation-recovery.json"
    path.write_text(json.dumps(receipt))
    return path, receipt


def reconcile_historical_preparation(prep, operator, path):
    output = StringIO()
    call_command(
        "research_autonomy_preflight",
        reconcile_preparation=str(prep.pk),
        receipt=str(path),
        operator=str(operator),
        stdout=output,
    )
    return json.loads(output.getvalue())


@pytest.mark.covers("migrations")
@pytest.mark.parametrize("parent", [PARENT, ("overbae", "0097_offline_eval_criteria")])
@pytest.mark.parametrize("missing_id", [False, True])
def test_cutover_repair_persists_before_schema_gate_and_waits_for_exact_call_graph(
    django_db_blocker, tmp_path, fake_modal, parent, missing_id
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, parent)
        records = historical(apps)
        assignment = records["assignment"]
        assignment.result = {"selection_locked": timezone.now().isoformat()}
        assignment.save(update_fields=["result"])
        prep = historical_preparation(
            apps, records, "starting", "" if missing_id else "fc-original", {}
        )
        original = (prep.state, prep.remote_id, deepcopy(prep.report), prep.touched_at)
        provider = fake_modal.adopt("fc-original")
        child = fake_modal.adopt("fc-original-child")
        provider.children.append(child)
        path, receipt = preparation_repair_request(prep, tmp_path)
        result = reconcile_historical_preparation(prep, assignment.created_by_id, path)
        assert result["pending"] and not result["exit_confirmed"]
        before = apps.get_model("overbae", "TrainingPreparation").objects.get(pk=prep.pk)
        assert before.remote_id == provider.object_id and before.state == original[0]
        assert not any(field.name == "submission" for field in before._meta.fields)
        assert before.touched_at == original[3]
        with pytest.raises(RuntimeError, match="qualification_overlaps_training_preparation"):
            migrate_apps(connection, ("overbae", "0098_preparation_submission_receipts"))
        # A failed gate must not erase the preceding operator attachment.
        assert reconcile_historical_preparation(prep, assignment.created_by_id, path) == result
        provider.unreachable = ConnectionError("Provider graph unavailable")
        assert reconcile_historical_preparation(prep, assignment.created_by_id, path)["pending"]
        provider.unreachable, provider.state = None, "done"
        assert reconcile_historical_preparation(prep, assignment.created_by_id, path)["pending"]
        child.state = "cancelled"
        settled = reconcile_historical_preparation(prep, assignment.created_by_id, path)
        assert not settled["pending"] and settled["exit_confirmed"]
        assert reconcile_historical_preparation(prep, assignment.created_by_id, path) == settled
        apps = migrate_apps(connection, ("overbae", "0098_preparation_submission_receipts"))
        saved = apps.get_model("overbae", "TrainingPreparation").objects.get(pk=prep.pk)
        assert saved.state == "failed" and saved.remote_id == provider.object_id
        assert saved.submission["legacy"]["state"] == original[0]
        assert saved.submission["legacy"]["remote_id"] == original[1]
        assert saved.submission["legacy"]["report"] == original[2]
        assert saved.submission["intent_resolution"]["receipt"] == receipt
        assert saved.submission["exit_confirmed_at"]
        assert fake_modal.spawns() == [] and fake_modal.cancelled == []


@pytest.mark.covers("migrations")
def test_historical_preparation_requires_positive_rejection_and_rejects_changed_receipts(
    django_db_blocker, tmp_path, fake_modal
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        prep = historical_preparation(apps, records, "failed", "", {"retryable": True})
        path, receipt = preparation_repair_request(
            prep, tmp_path, outcome="rejected_before_dispatch", provider_id=None
        )
        operator = records["assignment"].created_by_id
        outsider = apps.get_model("overbae", "User").objects.create(email="outsider@example.test")
        with pytest.raises(CommandError, match="membership"):
            reconcile_historical_preparation(prep, outsider.pk, path)
        for change in (
            {"binding": {**receipt["binding"], "preparation": "foreign"}},
            {"outcome": "not_found"},
            {"source": ""},
            {"evidence": {}},
            {"provider_id": "fc-unrelated"},
            {"source": "x" * 32769},
        ):
            path.write_text(json.dumps({**receipt, **change}))
            with pytest.raises(CommandError):
                reconcile_historical_preparation(prep, operator, path)
        path.write_text(json.dumps(receipt))
        first = reconcile_historical_preparation(prep, operator, path)
        assert first["exit_confirmed"] and not first["pending"]
        assert reconcile_historical_preparation(prep, operator, path) == first
        path.write_text(json.dumps({**receipt, "source": "different claimed evidence"}))
        with pytest.raises(CommandError, match="different immutable"):
            reconcile_historical_preparation(prep, operator, path)
        saved = apps.get_model("overbae", "TrainingPreparation").objects.get(pk=prep.pk)
        assert saved.state == "failed" and saved.remote_id == ""
        assert fake_modal.spawns() == [] and fake_modal.cancelled == []


@pytest.mark.covers("migrations")
def test_historical_preparation_repair_does_not_overwrite_an_existing_call_or_changed_record(
    django_db_blocker, tmp_path, fake_modal
):
    with scratch_database(django_db_blocker) as connection:
        apps = migrate_apps(connection, PARENT)
        records = historical(apps)
        prep = historical_preparation(apps, records, "running", "fc-retained", {})
        operator = records["assignment"].created_by_id
        path, receipt = preparation_repair_request(prep, tmp_path, provider_id="fc-other")
        with pytest.raises(CommandError, match="replace"):
            reconcile_historical_preparation(prep, operator, path)
        receipt["provider_id"] = "fc-retained"
        path.write_text(json.dumps(receipt))
        prep.config = {"runtime": {"app": "different-release"}}
        prep.save(update_fields=["config"])
        with pytest.raises(CommandError, match="exact retained"):
            reconcile_historical_preparation(prep, operator, path)
        assert fake_modal.spawns() == [] and fake_modal.cancelled == []
