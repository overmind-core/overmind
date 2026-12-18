import json
from uuid import uuid4

import pytest
from agent_fixtures import decision_response
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from factories import make_matrix_row, make_project, make_user
from pydantic import ValidationError

from overbae.core.errors import InputValidationError
from overbae.models import (
    AgentAction,
    AgentRun,
    DataPartitionPlan,
    Dataset,
    EvalRun,
    EvalSet,
    FinetuningJob,
    ManagedAgent,
    NativeEvaluationPlan,
)
from overbae.services import graph_memory, managed_agents, platform_operations
from overbae.services.agents import (
    context,
    decision_contracts,
    findings,
    objectives,
    observations,
    outcomes,
    plans,
    provider_messages,
    receipts,
    runtime,
    scheduling,
    tasks,
)
from overbae.services.datasets import land, partition_plans, pipeline_runner, rows, workbench
from overbae.services.platform_operations import lifecycle, records
from overbae.services.platform_operations.contracts import Caller

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def assignment_snapshot():
    def pin(key):
        return {"key": key, "revision": 1}

    assignments = [
        {
            "key": key,
            "agent_id": str(uuid4()),
            "brief": f"Inspect the {key} source",
            "scope": {
                "operations": ["read_project_records"],
                "limits": {"max_steps": 12},
                "decision_allowance": 4,
                "max_children": 0,
            },
            "obligation_ids": [pin(key)],
        }
        for key in ("left", "right", "consumer")
    ]
    prerequisite = {"assignment": pin("left"), "obligation": pin("left")}
    assignments[2].update(
        prerequisites=[prerequisite],
        input_bindings=[
            {
                "name": "source",
                "prerequisite": prerequisite,
                "output_reference": f"action:{uuid4()}",
                "pointer": "/records/0/id",
            }
        ],
    )
    return {
        "revision": 1,
        "assignments": assignments,
        "obligations": [
            {
                "key": key,
                "description": "Retain the inspected source",
                "output_kind": "read",
                "operation": "read_project_records",
                "argument_constraints": {"kind": "dataset"},
                "validity": "revalidate",
            }
            for key in ("left", "right", "consumer")
        ],
    }


def test_large_tool_responses_preserve_the_leads_assignment_and_outcome_contracts():
    snapshot = assignment_snapshot()
    plan = {
        **snapshot,
        "controlled_assignments": ["left", "right", "consumer"],
        "your_assignment": None,
        "accepted_prerequisites": [],
    }
    packet = observations.packet(
        {
            "continuation": {"plan_revision": 1},
            "inputs": {"offered_ids": [], "high_water": 0, "has_more": False},
            "shared_plan": plan,
            "actions": [
                {
                    "operation": "inspect_agent_artifact",
                    "id": str(uuid4()),
                    "result": {"content": "x" * observations.PACKET_BYTES},
                }
            ],
        }
    )
    assert observations.size(packet) <= observations.PACKET_BYTES
    assert packet["shared_plan"]["obligations"] == snapshot["obligations"]
    assert packet["shared_plan"]["assignments"] == snapshot["assignments"]


@pytest.mark.parametrize("fault", ["stale", "cycle", "owner", "binding", "server_state"])
def test_assignment_contract_rejects_invalid_dependency_authority(fault):
    payload = assignment_snapshot()
    plans.PlanSnapshot.model_validate(payload)
    if fault == "stale":
        payload["assignments"][2]["prerequisites"][0]["assignment"]["revision"] = 2
    elif fault == "cycle":
        payload["assignments"][0]["prerequisites"] = [
            {
                "assignment": {"key": "consumer", "revision": 1},
                "obligation": {"key": "consumer", "revision": 1},
            }
        ]
    elif fault == "owner":
        payload["assignments"][1]["obligation_ids"] = [{"key": "left", "revision": 1}]
    elif fault == "binding":
        payload["assignments"][2]["input_bindings"][0]["prerequisite"] = {
            "assignment": {"key": "right", "revision": 1},
            "obligation": {"key": "right", "revision": 1},
        }
    else:
        with pytest.raises(ValidationError):
            plans.AssignmentDefinition.model_validate(
                {**payload["assignments"][0], "state": "delivered"}
            )
        return
    with pytest.raises(ValidationError):
        plans.PlanSnapshot.model_validate(payload)


@pytest.mark.parametrize(
    "constraints", [{"limit": "2"}, {"invented_filter": 2}, {"kind": "unknown"}]
)
def test_obligation_constraints_cannot_coerce_or_invent_operation_arguments(constraints):
    payload = assignment_snapshot()
    payload["obligations"][0]["argument_constraints"] = constraints
    with pytest.raises(ValidationError):
        plans.PlanSnapshot.model_validate(payload)


def test_input_binding_preserves_types_and_escaped_keys_without_guessing():
    output = {"a/b": {"~rows": [{"enabled": False, "count": 0}]}}
    assert scheduling.bound_value(output, "/a~1b/~0rows/0/enabled") is False
    assert scheduling.bound_value(output, "/a~1b/~0rows/0/count") == 0
    for pointer in ("/a~1b/~0rows/01", "/a~1b/~0rows/1", "/a~2b", "a/b", "/missing"):
        with pytest.raises(InputValidationError):
            scheduling.bound_value(output, pointer)


def test_acceptance_parameters_cannot_change_the_selected_validator():
    request = {
        "objective": str(uuid4()),
        "assignment_key": "producer",
        "assignment_revision": 1,
        "obligation_key": "publication",
        "obligation_revision": 1,
        "validator": "artifact.retained.v1",
        "validator_parameters": {"artifact_kind": "cell"},
        "actions": [str(uuid4())],
        "validity": "pinned_snapshot",
        "cause": "delivered",
    }
    accepted = findings.AcceptanceRequest.model_validate(request)
    assert isinstance(accepted.validator_parameters, findings.ArtifactParameters)
    with pytest.raises(ValidationError):
        findings.AcceptanceRequest.model_validate({**request, "validator": "receipt.read.v1"})
    with pytest.raises(ValidationError):
        findings.AcceptanceRequest.model_validate({**request, "validator": "artifact.retained.v2"})


def test_required_review_cannot_substitute_an_unrelated_output():
    payload = assignment_snapshot()
    payload["obligations"][0]["required_review"] = {"key": "review", "revision": 1}
    payload["obligations"].append(
        {
            "key": "review",
            "description": "Review the required output",
            "output_kind": "review",
            "validity": "revalidate",
            "validator_parameters": {
                "targets": [
                    {
                        "assignment_key": "right",
                        "assignment_revision": 1,
                        "obligation_key": "right",
                        "obligation_revision": 1,
                    }
                ]
            },
        }
    )
    with pytest.raises(ValidationError, match="cover this obligation"):
        plans.PlanSnapshot.model_validate(payload)
    payload["obligations"][-1]["validator_parameters"]["targets"] = []
    unresolved = plans.PlanSnapshot.model_validate(payload)
    request = findings.AcceptanceRequest(
        objective=uuid4(),
        assignment_key=None,
        assignment_revision=None,
        obligation_key="review",
        obligation_revision=1,
        validator="review.coverage.v1",
        validator_parameters={"targets": []},
        actions=[uuid4()],
        validity="revalidate",
        cause="unresolved-review",
        review={
            "reviewer_task": uuid4(),
            "declaration_action": uuid4(),
            "coverage": [
                {
                    "acceptance_id": 1,
                    "reference": "action:" + str(uuid4()),
                    "fingerprint": "a" * 64,
                    "inspection_action": uuid4(),
                    "verdict": "supported",
                }
            ],
        },
    )
    checked = findings.review_evidence(None, request, unresolved.obligations[-1])
    assert checked.status == "unavailable" and checked.reasons[0].code == "review_targets_missing"


def test_retained_plan_revisions_cannot_be_redefined_and_dependencies_keep_their_pins():
    root = root_task()
    initial = plans.PlanSnapshot.model_validate(assignment_snapshot())
    plans.retain_snapshot(root, plans.PlanSnapshot(revision=0), initial, cause="initial")
    for field, changed in (
        ("assignments", initial.assignments[0].model_copy(update={"brief": "Different work"})),
        (
            "obligations",
            initial.obligations[0].model_copy(update={"argument_constraints": {"kind": "model"}}),
        ),
    ):
        revised = initial.model_copy(
            update={"revision": 2, field: [changed, *getattr(initial, field)[1:]]}
        )
        with pytest.raises(InputValidationError, match="cannot change its definition"):
            plans.retain_snapshot(root, initial, revised, cause=f"changed-{field}")
    changed = initial.assignments[0].model_copy(
        update={"revision": 2, "brief": "Updated source read"}
    )
    revised = initial.model_copy(
        update={"revision": 2, "assignments": [changed, *initial.assignments[1:]]}
    )
    retained = plans.retain_snapshot(root, initial, revised, cause="source-continued")
    assert retained.assignments[2].prerequisites[0].assignment.revision == 1
    original = plans.assignment_at(root, plans.AssignmentRef(key="left", revision=1))
    assert original.brief == initial.assignments[0].brief
    first_page = plans.page(root, after=0, limit=1)
    assert [row["revision"] for row in first_page["revisions"]] == [1]
    second_page = plans.page(root, after=first_page["next_cursor"], limit=1)
    assert [row["revision"] for row in second_page["revisions"]] == [2]
    assert second_page["next_cursor"] is None
    with pytest.raises(InputValidationError, match="different content"):
        plans.retain_snapshot(
            root, initial, initial.model_copy(update={"revision": 2}), cause="source-continued"
        )


def test_assignment_admission_is_durable_and_revisions_fence_only_affected_work():
    root = root_task()
    payload = assignment_snapshot()
    for definition in payload["assignments"]:
        definition["agent_id"] = str(bot(root, definition["key"]).pk)
    requested = plans.PlanSnapshot.model_validate(payload)
    first = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[
            plans.AssignmentDefinition.model_validate(item.model_dump(exclude={"task_id", "state"}))
            for item in requested.assignments
        ],
        obligations=requested.obligations,
        reason="Inspect independent sources before consuming the first result",
        cause="create",
    )
    replay = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[
            plans.AssignmentDefinition.model_validate(item.model_dump(exclude={"task_id", "state"}))
            for item in requested.assignments
        ],
        obligations=requested.obligations,
        reason="Inspect independent sources before consuming the first result",
        cause="create",
    )
    assert replay == first
    left = tasks.admit_assignment(
        root, plans.AssignmentRef(key="left", revision=1), expected_plan=first.revision
    )
    assert (
        tasks.admit_assignment(
            root, plans.AssignmentRef(key="left", revision=1), expected_plan=first.revision
        ).pk
        == left.pk
    )
    current = plans.snapshot(root)
    right = tasks.admit_assignment(
        root, plans.AssignmentRef(key="right", revision=1), expected_plan=current.revision
    )
    with pytest.raises(InputValidationError, match="accepted prerequisites"):
        tasks.admit_assignment(
            root,
            plans.AssignmentRef(key="consumer", revision=1),
            expected_plan=plans.snapshot(root).revision,
        )
    assert not root.objective_record.tasks.filter(assignment_key="consumer").exists()
    left_run = AgentRun.objects.create(
        task=left, step=1, state="prepared", lease_until=timezone.now(), packet={}
    )
    right_run = AgentRun.objects.create(
        task=right, step=1, state="prepared", lease_until=timezone.now(), packet={}
    )
    right_version = right.version
    current = plans.snapshot(root)
    changed = plans.AssignmentDefinition.model_validate(
        current.assignments[0].model_dump(exclude={"task_id", "state"})
    ).model_copy(update={"revision": 2, "brief": "Inspect the corrected source"})
    next_plan = plans.update_assignments(
        root,
        expected_revision=current.revision,
        assignments=[changed],
        reason="The first source scope changed",
        cause="revise-left",
    )
    left.refresh_from_db()
    right.refresh_from_db()
    left_run.refresh_from_db()
    right_run.refresh_from_db()
    assert left.state == "cancelled" and left_run.state == "superseded"
    assert (
        right.state == "queued" and right.version == right_version and right_run.state == "prepared"
    )
    consumer = next(item for item in next_plan.assignments if item.key == "consumer")
    assert consumer.state == "superseded" and consumer.prerequisites[0].assignment.revision == 1
    continued = tasks.admit_assignment(
        root, plans.AssignmentRef(key="left", revision=2), expected_plan=next_plan.revision
    )
    assert continued.pk != left.pk and continued.assignment_key == left.assignment_key
    assert plans.assignment_at(root, plans.AssignmentRef(key="left", revision=1)).task_id == left.pk
    assert not continued.runs.exists()


def test_assignment_updates_cannot_expand_authority_or_change_a_sibling():
    root = root_task()
    initial = plans.PlanSnapshot.model_validate(assignment_snapshot())
    for item in initial.assignments:
        item.agent_id = bot(root, item.key).pk
    definitions = [
        plans.AssignmentDefinition.model_validate(item.model_dump(exclude={"task_id", "state"}))
        for item in initial.assignments[:2]
    ]
    definitions[0].scope.max_children = 1
    definitions[0].scope.decision_allowance = 8
    definitions[0].scope.limits.max_steps = 12
    plans.update_assignments(
        root,
        expected_revision=0,
        assignments=definitions,
        obligations=[
            *initial.obligations[:2],
            initial.obligations[0].model_copy(update={"key": "lead_owned"}),
        ],
        reason="Independent inspections",
        cause="start",
    )
    current = plans.snapshot(root)
    left = tasks.admit_assignment(
        root, plans.AssignmentRef(key="left", revision=1), expected_plan=current.revision
    )
    current = plans.snapshot(root)
    sibling = definitions[1].model_copy(update={"revision": 2, "brief": "Hijacked source"})
    with pytest.raises(InputValidationError, match="another assignment"):
        plans.update_assignments(
            left,
            expected_revision=current.revision,
            assignments=[sibling],
            reason="Change sibling",
            cause="forbidden",
        )
    child = plans.AssignmentDefinition(
        key="nested",
        agent_id=bot(root, "Nested").pk,
        brief="Inspect the bounded source",
        scope=plans.AssignmentScope(
            operations=["read_project_records"],
            limits={"max_steps": 12},
            decision_allowance=4,
            max_children=0,
        ),
        parent_assignment=plans.AssignmentRef(key="left", revision=1),
    )
    child.obligation_ids = [plans.AssignmentRef(key="lead_owned", revision=1)]
    with pytest.raises(InputValidationError, match="transfer another owner's obligation"):
        plans.update_assignments(
            left,
            expected_revision=current.revision,
            assignments=[child],
            reason="Move the lead obligation",
            cause="stolen",
        )
    child.obligation_ids = []
    child.scope.operations.append("train_model")
    with pytest.raises(InputValidationError, match="operations exceed"):
        plans.update_assignments(
            left,
            expected_revision=current.revision,
            assignments=[child],
            reason="Need a second reader",
            cause="expanded",
        )
    assert plans.snapshot(root).revision == current.revision
    child.scope.operations.remove("train_model")
    nested = plans.update_assignments(
        left,
        expected_revision=current.revision,
        assignments=[child],
        reason="Need a second reader",
        cause="nested",
    )
    assert plans.controlled_keys(left, plan=nested) == {"nested"}
    assert "right" not in plans.controlled_keys(left, plan=nested)
    right = tasks.admit_assignment(
        root, plans.AssignmentRef(key="right", revision=1), expected_plan=nested.revision
    )
    current = plans.snapshot(root)
    forbidden = child.model_copy(
        update={
            "key": "forbidden",
            "parent_assignment": plans.AssignmentRef(key="right", revision=1),
        }
    )
    with pytest.raises(InputValidationError, match="delegation allowance"):
        plans.update_assignments(
            right,
            expected_revision=current.revision,
            assignments=[forbidden],
            reason="Create unpermitted descendant",
            cause="zero-children",
        )
    cancelled = plans.AssignmentDefinition.model_validate(
        current.assignments[0].model_dump(exclude={"task_id", "state"})
    ).model_copy(
        update={"revision": 2, "obligation_ids": [plans.AssignmentRef(key="left", revision=2)]}
    )
    retired = current.obligations[0].model_copy(update={"revision": 2, "required": False})
    closed = plans.update_assignments(
        root,
        expected_revision=current.revision,
        assignments=[cancelled],
        obligations=[retired],
        cancel=["left"],
        reason="Retire obsolete work atomically",
        cause="cancel-and-retire",
    )
    assert next(item for item in closed.assignments if item.key == "left").state == "cancelled"
    assert next(item for item in closed.assignments if item.key == "nested").state == "superseded"
    assert next(item for item in closed.obligations if item.key == "left").required is False


def test_scope_revocation_propagates_through_subdelegation_to_its_consumers():
    root = root_task()
    parent = plans.AssignmentDefinition(
        key="parent",
        agent_id=bot(root, "Parent").pk,
        brief="Coordinate source inspection",
        scope=plans.AssignmentScope(
            operations=["read_project_records", "query_dataset_version"],
            limits={},
            decision_allowance=10,
            max_children=1,
        ),
    )
    plan = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[parent],
        reason="Assign bounded investigation",
        cause="parent",
    )
    parent_task = tasks.admit_assignment(
        root, plans.AssignmentRef(key="parent", revision=1), expected_plan=plan.revision
    )
    output = plans.Obligation(
        key="source",
        description="Retain source inspection",
        output_kind="read",
        operation="read_project_records",
        validity="revalidate",
    )
    child = plans.AssignmentDefinition(
        key="child",
        agent_id=bot(root, "Child").pk,
        brief="Inspect the source",
        scope=plans.AssignmentScope(
            operations=["read_project_records", "query_dataset_version"],
            limits={},
            decision_allowance=4,
            max_children=0,
        ),
        parent_assignment=plans.AssignmentRef(key="parent", revision=1),
        obligation_ids=[plans.AssignmentRef(key="source", revision=1)],
    )
    plan = plans.update_assignments(
        parent_task,
        expected_revision=plans.snapshot(root).revision,
        assignments=[child],
        obligations=[output],
        reason="Inspect through a specialist",
        cause="child",
    )
    child_task = tasks.admit_assignment(
        parent_task, plans.AssignmentRef(key="child", revision=1), expected_plan=plan.revision
    )
    consumer = plans.AssignmentDefinition(
        key="consumer",
        agent_id=bot(root, "Consumer").pk,
        brief="Use source result",
        scope=plans.AssignmentScope(
            operations=["read_project_records"], limits={}, decision_allowance=4, max_children=0
        ),
        prerequisites=[
            plans.Prerequisite(
                assignment=plans.AssignmentRef(key="child", revision=1),
                obligation=plans.AssignmentRef(key="source", revision=1),
            )
        ],
    )
    plan = plans.update_assignments(
        root,
        expected_revision=plans.snapshot(root).revision,
        assignments=[consumer],
        reason="Consume the delegated result",
        cause="consumer",
    )
    parent = parent.model_copy(deep=True)
    parent.revision = 2
    parent.scope.operations.remove("query_dataset_version")
    updated = plans.update_assignments(
        root,
        expected_revision=plan.revision,
        assignments=[parent],
        reason="Remove row querying authority",
        cause="narrow",
    )
    child_task.refresh_from_db()
    assert child_task.state == "cancelled"
    assert {item.key for item in updated.assignments if item.state == "superseded"} == {
        "child",
        "consumer",
    }


@pytest.mark.parametrize(
    "fault", ["changed_source", "receiver_scope", "receiver_scope_changed_source", "exact_receipt"]
)
def test_assignment_inputs_revalidate_sources_and_preserve_receiver_scope(fault):
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Original source")
    obligation = plans.Obligation(
        key="inventory",
        description="Read the named dataset",
        output_kind="read",
        operation="read_project_records",
        validity="revalidate",
    )
    producer = plans.AssignmentDefinition(
        key="producer",
        agent_id=bot(root, "Producer").pk,
        brief="Inspect the dataset",
        scope=plans.AssignmentScope(
            operations=["read_project_records"], limits={}, decision_allowance=4, max_children=0
        ),
        obligation_ids=[plans.AssignmentRef(key="inventory", revision=1)],
    )
    plan = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[producer],
        obligations=[obligation],
        reason="Inspect source",
        cause="source",
    )
    child = tasks.admit_assignment(
        root, plans.AssignmentRef(key="producer", revision=1), expected_plan=plan.revision
    )
    sources = []
    for number, parameters in enumerate(
        (
            {"kind": "dataset", "id": str(dataset.pk), "fields": ["name"]},
            {"kind": "dataset", "fields": ["name"]},
        ),
        start=1,
    ):
        run = AgentRun.objects.create(
            task=child, step=number, state="accepted", lease_until=timezone.now(), packet={}
        )
        action = AgentAction.objects.create(run=run, operation="read_project_records", arguments={})
        result = platform_operations.execute(
            "read_project_records",
            Caller(root.project, root.event.created_at, action=action, task=child),
            parameters,
        )
        action.state, action.result = "succeeded", result
        action.save(update_fields=["state", "result"])
        sources.append(action)
    request = findings.AcceptanceRequest(
        objective=root.objective_record_id,
        assignment_key="producer",
        assignment_revision=1,
        obligation_key="inventory",
        obligation_revision=1,
        validator="receipt.read.v1",
        actions=[sources[0].pk],
        validity="revalidate",
        cause="observed",
    )
    event = findings.resolve_acceptance(
        Caller(root.project, root.event.created_at, task=root), request
    )
    assert event.payload["result"]["status"] == "accepted"
    prerequisite = plans.Prerequisite(
        assignment=plans.AssignmentRef(key="producer", revision=1),
        obligation=plans.AssignmentRef(key="inventory", revision=1),
    )
    consumer = plans.AssignmentDefinition(
        key="consumer",
        agent_id=bot(root, "Consumer").pk,
        brief="Consume the inspected source",
        scope=plans.AssignmentScope(
            operations=["query_dataset_version"]
            if fault.startswith("receiver_scope")
            else ["read_project_records", "inspect_receipt"],
            limits={},
            decision_allowance=4,
            max_children=0,
        ),
        prerequisites=[prerequisite],
        input_bindings=[]
        if fault == "changed_source"
        else [
            plans.InputBinding(
                prerequisite=prerequisite,
                name="dataset",
                output_reference=f"action:{sources[0].pk}",
                pointer="/records/0/facts/name",
            )
        ],
    )
    plan = plans.update_assignments(
        root,
        expected_revision=plans.snapshot(root).revision,
        assignments=[consumer],
        reason="Use accepted evidence",
        cause="consume",
    )
    if fault == "changed_source":
        dataset.name = "Changed after acceptance"
        dataset.save(update_fields=["name"])
    if fault != "exact_receipt":
        with pytest.raises(InputValidationError, match="not been accepted|cannot read this input"):
            tasks.admit_assignment(
                root,
                plans.AssignmentRef(key="consumer", revision=1),
                expected_plan=plan.revision,
                source_events=[event],
            )
        assert not root.objective_record.tasks.filter(assignment_key="consumer").exists()
        if fault.startswith("receiver_scope"):
            recorded = root.objective_record.events.filter(kind="acceptance_recorded").count()
            for attempt in range(3):
                scheduling.advance(root, cause=f"scope-blocked:{attempt}")
            assert (
                root.objective_record.events.filter(kind="acceptance_recorded").count() == recorded
            )
            waiting = next(
                item
                for item in plans.context(root)["shared_plan"]["assignments"]
                if item["key"] == "consumer"
            )
            assert "cannot read this input" in waiting["dependency"]["reason"]
            notices = root.objective_record.events.filter(kind="dependency_needed")
            before = notices.count()
            ManagedAgent.objects.filter(pk=consumer.agent_id).update(enabled=False)
            scheduling.advance(root, cause="receiver-disabled")
            ManagedAgent.objects.filter(pk=consumer.agent_id).update(enabled=True)
            scheduling.advance(root, cause="receiver-enabled")
            scheduling.advance(root, cause="receiver-unchanged")
            assert notices.count() == before + 2
            waiting = next(
                item
                for item in plans.context(root)["shared_plan"]["assignments"]
                if item["key"] == "consumer"
            )
            assert "cannot read this input" in waiting["dependency"]["reason"]
            if fault == "receiver_scope_changed_source":
                dataset.name = "Changed while receiver was blocked"
                dataset.save(update_fields=["name"])
            consumer.revision = 2
            consumer.scope.operations = ["read_project_records", "inspect_receipt"]
            plans.update_assignments(
                root,
                expected_revision=plans.snapshot(root).revision,
                assignments=[consumer],
                reason="Allow inspection of the assigned input",
                cause="repair-scope",
            )
            scheduling.advance(root, cause="scope-repaired")
            scheduling.advance(root, cause="scope-repaired-retry")
            assert root.objective_record.tasks.filter(assignment_key="consumer").count() == (
                0 if fault == "receiver_scope_changed_source" else 1
            )
        else:
            dataset.name = "Original source"
            dataset.save(update_fields=["name"])
            scheduling.advance(root, cause="source-restored")
            assert root.objective_record.tasks.filter(assignment_key="consumer").count() == 1
    else:
        receiver = tasks.admit_assignment(
            root,
            plans.AssignmentRef(key="consumer", revision=1),
            expected_plan=plan.revision,
            source_events=[event],
        )
        assert receiver.grant["accepted_inputs"]["dataset"]["value"] == dataset.name
        assert not receiver.predecessors.exists()
        assert platform_operations.execute(
            "inspect_receipt",
            Caller(root.project, root.event.created_at, task=receiver),
            {"action": str(sources[0].pk)},
        )["id"] == str(sources[0].pk)
        with pytest.raises(InputValidationError, match="unavailable"):
            platform_operations.execute(
                "inspect_receipt",
                Caller(root.project, root.event.created_at, task=receiver),
                {"action": str(sources[1].pk)},
            )
        caller = Caller(root.project, root.event.created_at, task=receiver)
        original = context.section(caller, "accepted_inputs")
        assert original["bindings"]["dataset"]["value"] == "Original source"
        for unavailable in ("permission", "changed"):
            if unavailable == "permission":
                receiver.grant["operations"].remove("read_project_records")
                receiver.save(update_fields=["grant"])
            else:
                dataset.name = "Changed source"
                dataset.save(update_fields=["name"])
            result = context.section(caller, "accepted_inputs")
            assert result["bindings"]["dataset"] == {"unavailable": True}
            assert result["acceptances"] == [
                {"event": receiver.grant["input_acceptances"][0], "unavailable": True}
            ]
            assert "Original source" not in json.dumps(
                provider_messages.messages(runtime.decision_packet(receiver))
            )
            if unavailable == "permission":
                receiver.grant["operations"].append("read_project_records")
                receiver.save(update_fields=["grant"])
            else:
                dataset.name = "Original source"
                dataset.save(update_fields=["name"])
            assert context.section(caller, "accepted_inputs") == original


def test_dependency_scheduler_starts_only_ready_consumers_without_a_lead_decision():
    root = root_task()
    payload = assignment_snapshot()
    payload["assignments"][2]["input_bindings"] = []
    for definition in payload["assignments"]:
        definition["agent_id"] = str(bot(root, definition["key"]).pk)
    blocked = {
        **payload["assignments"][2],
        "key": "blocked",
        "agent_id": str(bot(root, "Blocked consumer").pk),
        "obligation_ids": [],
        "prerequisites": [
            {
                "assignment": {"key": "right", "revision": 1},
                "obligation": {"key": "right", "revision": 1},
            }
        ],
    }
    requested = plans.PlanSnapshot.model_validate(
        {**payload, "assignments": [*payload["assignments"], blocked]}
    )
    plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[
            plans.AssignmentDefinition.model_validate(item.model_dump(exclude={"task_id", "state"}))
            for item in requested.assignments
        ],
        obligations=requested.obligations,
        reason="Independent producers and their consumers",
        cause="parallel",
    )
    first = scheduling.advance(root, cause="initial")
    assert {
        task.assignment_key for task in root.objective_record.tasks.filter(pk__in=first["admitted"])
    } == {"left", "right"}
    left = root.objective_record.tasks.get(assignment_key="left")
    right = root.objective_record.tasks.get(assignment_key="right")
    run = AgentRun.objects.create(
        task=left, step=1, state="accepted", lease_until=timezone.now(), packet={}
    )
    action = AgentAction.objects.create(run=run, operation="read_project_records", arguments={})
    action.result = platform_operations.execute(
        "read_project_records",
        Caller(root.project, root.event.created_at, action=action, task=left),
        {"kind": "dataset"},
    )
    action.state = "succeeded"
    action.save(update_fields=["state", "result"])
    findings.resolve_acceptance(
        Caller(root.project, root.event.created_at, task=root),
        findings.AcceptanceRequest(
            objective=root.objective_record_id,
            assignment_key="left",
            assignment_revision=1,
            obligation_key="left",
            obligation_revision=1,
            validator="receipt.read.v1",
            actions=[action.pk],
            validity="revalidate",
            cause="left-result",
        ),
    )
    second = scheduling.advance(root, cause="left-delivered")
    assert {
        task.assignment_key
        for task in root.objective_record.tasks.filter(pk__in=second["admitted"])
    } == {"consumer"}
    assert second["waiting"][0]["assignment"]["key"] == "blocked"
    assert not root.objective_record.tasks.filter(assignment_key="blocked").exists()
    right.refresh_from_db()
    root.refresh_from_db()
    assert right.state == "queued" and root.steps == 0 and not root.runs.exists()
    assert not scheduling.advance(root, cause="repeated-delivery")["admitted"]
    assert root.objective_record.tasks.filter(assignment_key="consumer").count() == 1
    notices = root.objective_record.events.filter(kind="dependency_needed")
    assert notices.count() == 2
    current = plans.snapshot(root)
    plans.update_assignments(
        root,
        expected_revision=current.revision,
        obligations=[current.obligations[0].model_copy(update={"key": "independent"})],
        reason="Retain an unrelated source check",
        cause="unrelated",
    )
    assert not scheduling.advance(root, cause="another-transition")["admitted"]
    assert notices.count() == 2


@pytest.mark.parametrize("change", ["cancel", "cycle", "owner"])
def test_required_review_is_a_scheduling_dependency_for_cycles_and_revocation(change):
    root = root_task()
    payload = assignment_snapshot()
    for definition in payload["assignments"]:
        definition["agent_id"] = str(bot(root, definition["key"]).pk)
    payload["assignments"][2]["input_bindings"] = []
    payload["assignments"][1]["obligation_ids"] = [{"key": "review", "revision": 1}]
    payload["assignments"][1]["prerequisites"] = [
        {
            "assignment": {"key": "consumer" if change == "cycle" else "left", "revision": 1},
            "obligation": {"key": "consumer" if change == "cycle" else "left", "revision": 1},
        }
    ]
    payload["obligations"][0]["required_review"] = {"key": "review", "revision": 1}
    payload["obligations"][1] = {
        "key": "review",
        "description": "Check the producer before its consumer starts",
        "output_kind": "review",
        "validity": "revalidate",
        "validator_parameters": {
            "targets": [
                {
                    "assignment_key": "left",
                    "assignment_revision": 1,
                    "obligation_key": "left",
                    "obligation_revision": 1,
                }
            ]
        },
    }
    if change == "cycle":
        with pytest.raises(ValidationError, match="acyclic"):
            plans.PlanSnapshot.model_validate(payload)
        return
    reviewer = payload["assignments"].pop(1) if change == "owner" else None
    requested = plans.PlanSnapshot.model_validate(payload)
    current = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=[
            plans.AssignmentDefinition.model_validate(item.model_dump(exclude={"task_id", "state"}))
            for item in requested.assignments
        ],
        obligations=requested.obligations,
        reason="Require an independent review",
        cause="create",
    )
    updated = plans.update_assignments(
        root,
        expected_revision=current.revision,
        **({"assignments": [reviewer]} if reviewer else {"cancel": ["right"]}),
        reason="Change review ownership",
        cause="change-review",
    )
    assert {item.key: item.state for item in updated.assignments} == {
        "left": "planned",
        "right": "planned" if reviewer else "cancelled",
        "consumer": "superseded",
    }


def test_input_acknowledgements_require_applied_actions_and_survive_episode_turnover():
    root = root_task()
    offered = runtime.packet(root)["inputs"]
    initial = offered["delivered_ids"]
    assert len(initial) == 1
    run = AgentRun.objects.create(
        task=root,
        step=1,
        state="answered",
        lease_until=timezone.now(),
        packet={"version": root.version, "context": {"inputs": offered}},
    )
    action = AgentAction.objects.create(run=run, operation="wait", arguments={})
    with pytest.raises(InputValidationError, match="applied action"):
        objectives.acknowledge_inputs(action, initial)
    later = objectives.record_input(
        root.objective_record,
        task=root,
        key="later",
        kind="input_received",
        payload={"text": "Investigate the new evidence"},
    )
    private = objectives.record_input(
        root.objective_record,
        task=root,
        key="recipient",
        kind="input_received",
        payload={"text": "For a specialist only"},
        recipient_key="specialist",
    )
    assert private.pk not in objectives.offered_inputs(root)["offered_ids"]
    with pytest.raises(RuntimeError, match="commit interrupted"), transaction.atomic():
        action.state = "succeeded"
        action.save(update_fields=["state"])
        objectives.acknowledge_inputs(action, initial)
        raise RuntimeError("commit interrupted")
    assert set(objectives.offered_inputs(root)["offered_ids"]) == {*initial, later.pk}
    action.refresh_from_db()
    assert action.state == "prepared"
    action.state = "succeeded"
    action.save(update_fields=["state"])
    with pytest.raises(InputValidationError, match="offered"):
        objectives.acknowledge_inputs(action, [later.pk])
    objectives.acknowledge_inputs(action, initial)
    objectives.acknowledge_inputs(action, initial)
    assert root.objective_record.events.filter(kind="input_handled").count() == 1
    root.state = "succeeded"
    root.completed_at = timezone.now()
    root.save(update_fields=["state", "completed_at"])
    objectives.episode_finished(root)
    successor = objectives.admit_episode(root.objective_record, input_event=later)
    assert successor.pk != root.pk
    assert objectives.offered_inputs(successor)["offered_ids"] == [later.pk]


def test_read_acceptance_rechecks_facts_and_visibility_without_writes():
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Observed cases")
    child = admit_specialist(root, "Reader")
    source = decide(
        child,
        "read_project_records",
        parameters={"kind": "dataset", "id": str(dataset.pk), "fields": ["name"]},
    )
    assert source.state == "succeeded", source.result
    assert "system_prompt" not in source.run.packet
    assert source.arguments["validated_parameters"]["id"] == str(dataset.pk)
    obligation = plans.Obligation.model_validate(
        {
            "key": "inventory",
            "description": "Inspect the exact dataset",
            "output_kind": "read",
            "operation": "read_project_records",
            "argument_constraints": {"id": str(dataset.pk)},
            "validity": "revalidate",
        }
    )
    request = findings.AcceptanceRequest.model_validate(
        {
            "objective": str(child.objective_record_id),
            "assignment_key": child.assignment_key,
            "assignment_revision": child.assignment_revision,
            "obligation_key": obligation.key,
            "obligation_revision": 1,
            "validator": "receipt.read.v1",
            "actions": [str(source.pk)],
            "validity": "revalidate",
            "cause": "read-completed",
        }
    )
    caller = Caller(child.project, child.event.created_at, task=child)
    with CaptureQueriesContext(connection) as queries:
        accepted = findings.operation_evidence(caller, request, obligation)
    assert accepted.status == "accepted" and accepted.outputs == [f"action:{source.pk}"], accepted
    assert not any(
        row["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for row in queries
    )
    wrong = findings.operation_evidence(
        caller,
        request,
        obligation.model_copy(update={"argument_constraints": {"id": str(uuid4())}}),
    )
    assert wrong.status == "unavailable" and wrong.reasons[0].code == "wrong_arguments"
    foreign = findings.operation_evidence(
        Caller(root.project, root.event.created_at, task=root),
        request.model_copy(update={"assignment_key": None, "assignment_revision": None}),
        obligation,
    )
    assert foreign.status == "unavailable" and foreign.reasons[0].code == "wrong_producer"
    dataset.name = "Renamed cases"
    dataset.save(update_fields=["name"])
    changed = findings.operation_evidence(caller, request, obligation)
    assert changed.status == "unavailable" and changed.reasons[0].code == "source_changed"
    historical = request.model_copy(update={"validity": "pinned_snapshot"})
    assert (
        findings.operation_evidence(caller, historical, obligation).source_stamps
        == accepted.source_stamps
    )
    dataset.delete()
    hidden = findings.operation_evidence(caller, historical, obligation)
    assert hidden.status == "unavailable" and hidden.reasons[0].code == "source_unavailable"


def test_acceptance_is_deduplicated_but_new_observations_revalidate_the_current_contract():
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Current source")
    obligation = plans.Obligation.model_validate(
        {
            "key": "inventory",
            "description": "Inspect the current source",
            "output_kind": "read",
            "operation": "read_project_records",
            "validity": "revalidate",
        }
    )
    first = plans.PlanSnapshot(revision=1, obligations=[obligation], actor=root.pk)
    plans.retain_snapshot(root, plans.PlanSnapshot(revision=0), first, cause="initial-plan")
    action = decide(
        root,
        "read_project_records",
        parameters={"kind": "dataset", "id": str(dataset.pk), "fields": ["name"]},
    )
    request = findings.AcceptanceRequest(
        objective=root.objective_record_id,
        assignment_key=None,
        assignment_revision=None,
        obligation_key=obligation.key,
        obligation_revision=1,
        validator=obligation.validator,
        actions=[action.pk],
        validity=obligation.validity,
        cause="first-check",
    )
    caller = Caller(root.project, root.event.created_at, task=root)
    accepted = findings.resolve_acceptance(caller, request)
    assert accepted.payload["result"]["status"] == "accepted"
    assert findings.resolve_acceptance(caller, request).pk == accepted.pk
    with pytest.raises(InputValidationError, match="different evidence"):
        findings.resolve_acceptance(caller, request.model_copy(update={"actions": [uuid4()]}))
    dataset.name = "Changed source"
    dataset.save(update_fields=["name"])
    fresh = findings.resolve_acceptance(
        caller, request.model_copy(update={"cause": "closeout-check"})
    )
    assert fresh.pk != accepted.pk and fresh.payload["result"]["status"] == "unavailable"
    revised = first.model_copy(
        update={"revision": 2, "obligations": [obligation.model_copy(update={"revision": 2})]}
    )
    plans.retain_snapshot(root, first, revised, cause="revise-obligation")
    with pytest.raises(InputValidationError, match="no longer current"):
        findings.resolve_acceptance(caller, request)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["unrelated", "obligation", "grant"])
def test_acceptance_fences_its_evidence_scope_without_serializing_independent_branches(change):
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Retained source")
    obligation = plans.Obligation(
        key="inventory",
        description="Inspect the current source",
        output_kind="read",
        operation="read_project_records",
        validity="revalidate",
    )
    current = plans.update_assignments(
        root,
        expected_revision=0,
        obligations=[obligation],
        reason="Inspect a retained source",
        cause="initial",
    )
    source = decide(
        root,
        "read_project_records",
        parameters={"kind": "dataset", "id": str(dataset.pk)},
    )
    request = findings.AcceptanceRequest(
        objective=root.objective_record_id,
        assignment_key=None,
        assignment_revision=None,
        obligation_key=obligation.key,
        obligation_revision=1,
        validator=obligation.validator,
        actions=[source.pk],
        validity="revalidate",
        cause="observation",
    )
    changed = False

    def interleave(execute, sql, params, many, context):
        nonlocal changed
        result = execute(sql, params, many, context)
        if not changed and 'FROM "overbae_dataset"' in sql:
            assert not connection.in_atomic_block
            changed = True
            if change == "grant":
                root.grant = {**root.grant, "operations": ["inspect_receipt"]}
                root.save(update_fields=["grant"])
            else:
                revised = obligation.model_copy(
                    update={"key": "another", "description": "An independent outcome"}
                    if change == "unrelated"
                    else {"revision": 2, "description": "A changed outcome"}
                )
                plans.update_assignments(
                    root,
                    expected_revision=current.revision,
                    obligations=[revised],
                    reason="A concurrent controller update",
                    cause="concurrent",
                )
        return result

    caller = Caller(root.project, root.event.created_at, task=root)
    with connection.execute_wrapper(interleave):
        if change == "unrelated":
            accepted = findings.resolve_acceptance(caller, request)
            assert accepted.payload["result"]["status"] == "accepted", accepted.payload
        else:
            with pytest.raises(InputValidationError, match="no longer current|scope changed"):
                findings.resolve_acceptance(caller, request)
    assert changed
    assert root.objective_record.events.filter(kind="acceptance_recorded").count() == (
        1 if change == "unrelated" else 0
    )


def test_receipt_inspection_preserves_record_facts_without_requiring_internal_selection():
    root = root_task()
    Dataset.objects.create(project=root.project, name="First source")
    Dataset.objects.create(project=root.project, name="Second source")
    planned = decide(
        root,
        "revise_plan",
        expected_plan_revision=0,
        text="Read the source inventory",
        obligations=[
            {
                "key": "inventory",
                "description": "Read the recorded datasets",
                "output_kind": "read",
                "operation": "read_project_records",
                "argument_constraints": {"kind": "dataset"},
                "validity": "revalidate",
            }
        ],
    )
    assert planned.state == "succeeded", planned.result
    source = decide(root, "read_project_records", parameters={"kind": "dataset"})
    inspected = decide(root, "inspect_receipt", parameters={"action": str(source.pk)})
    operation = platform_operations.OPERATIONS["inspect_receipt"]
    assert "selection" not in inspected.result["page"]
    assert operation.inspection_stamps(inspected, inspected.result) == {
        f"action:{source.pk}": findings.read_stamp(source)
    }
    partial = {**inspected.result, "page": {**inspected.result["page"], "records": []}}
    assert operation.inspection_stamps(inspected, partial) == {}


@pytest.mark.parametrize("source_kind", ["criteria", "scores"])
def test_read_acceptance_distinguishes_current_evaluation_facts_from_accessible_snapshots(
    source_kind,
):
    root = root_task()
    suite = EvalSet.objects.create(project=root.project, name="Source criteria")
    criterion = make_matrix_row(root.project, "Tool contract")
    suite.rows.add(criterion)
    if source_kind == "criteria":
        operation = "inspect_evaluation_set"
        parameters = {"eval_set": str(suite.pk)}
    else:
        dataset = Dataset.objects.create(project=root.project, name="Scored examples")
        land.land_rows(dataset, [{"input": "task", "expected_output": "answer"}])
        dataset.refresh_from_db()
        evaluation = EvalRun.objects.create(
            project=root.project,
            dataset=dataset,
            cell=dataset.active_cell,
            eval_set=suite,
            matrix=suite.matrix_snapshot(),
            status="completed",
            summary={"rows": 1, "scored": 0, "score": None},
        )
        operation = "inspect_evaluation_scores"
        parameters = {"run": str(evaluation.pk)}
    plans.update_assignments(
        root,
        expected_revision=0,
        obligations=[
            {
                "key": "facts",
                "description": "Read evaluation facts",
                "output_kind": "read",
                "operation": operation,
                "validity": "revalidate",
            }
        ],
        reason="Read evaluation facts",
        cause="plan",
    )
    source = decide(root, operation, parameters=parameters)
    assert source.state == "succeeded", source.result
    inspection = decide(
        root,
        "inspect_receipt",
        parameters={"action": str(source.pk), "limit": 100},
    )
    assert platform_operations.OPERATIONS["inspect_receipt"].inspection_stamps(
        inspection, inspection.result
    ).get(f"action:{source.pk}") == findings.read_stamp(source)
    obligation = plans.Obligation(
        key="facts",
        description="Read evaluation facts",
        operation=operation,
        output_kind="read",
        validity="revalidate",
    )
    request = findings.AcceptanceRequest(
        objective=root.objective_record_id,
        assignment_key=None,
        assignment_revision=None,
        obligation_key=obligation.key,
        obligation_revision=1,
        validator=obligation.validator,
        actions=[source.pk],
        validity="revalidate",
        cause="observed",
    )
    caller = Caller(root.project, root.event.created_at, task=root)
    with CaptureQueriesContext(connection) as queries:
        accepted = findings.operation_evidence(caller, request, obligation)
    assert accepted.status == "accepted", accepted
    assert not any(
        query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for query in queries
    )
    if source_kind == "criteria":
        criterion.source = "The response names the actual tool failure."
        criterion.save(update_fields=["source"])
    else:
        evaluation.summary = {"rows": 1, "scored": 1, "score": 0.5}
        evaluation.save(update_fields=["summary"])
    changed = findings.operation_evidence(caller, request, obligation)
    assert changed.status == "unavailable" and changed.reasons[0].code == "source_changed", changed
    pinned = findings.operation_evidence(
        caller, request.model_copy(update={"validity": "pinned_snapshot"}), obligation
    )
    assert pinned.status == "accepted" and pinned.source_stamps == accepted.source_stamps
    root.grant = {**root.grant, "operations": ["inspect_receipt"]}
    root.save(update_fields=["grant"])
    denied = findings.operation_evidence(caller, request, obligation)
    assert denied.status == "unavailable" and denied.reasons[0].code == "source_unavailable"


def test_suite_review_requires_all_retained_criteria_and_does_not_mint_new_proof():
    root = root_task()
    suite = EvalSet.objects.create(project=root.project, name="Review contract")
    suite.rows.add(
        make_matrix_row(root.project, "Accuracy"), make_matrix_row(root.project, "Tools")
    )
    plans.update_assignments(
        root,
        expected_revision=0,
        obligations=[
            {
                "key": "criteria",
                "description": "Read the grading criteria",
                "output_kind": "read",
                "operation": "inspect_evaluation_set",
                "validity": "revalidate",
            }
        ],
        reason="Read the grading criteria",
        cause="plan",
    )
    full = decide(root, "inspect_evaluation_set", parameters={"eval_set": str(suite.pk)})
    partial = decide(
        root,
        "inspect_evaluation_set",
        parameters={"eval_set": str(suite.pk), "limit": 1},
    )
    operation = platform_operations.OPERATIONS["inspect_evaluation_set"]
    reference = f"eval_set:{suite.pk}"
    assert reference not in operation.inspection_stamps(partial, partial.result)
    wrapped = decide(root, "inspect_receipt", parameters={"action": str(full.pk)})
    proof = platform_operations.OPERATIONS["inspect_receipt"].inspection_stamps
    assert proof(wrapped, wrapped.result)[reference] == full.result["criteria_fingerprint"]
    compacted = {
        **wrapped.result,
        "page": {**wrapped.result["page"], "grading_criteria": {"count": 2}},
    }
    assert reference not in proof(wrapped, compacted)
    suite.rows.add(make_matrix_row(root.project, "Coverage"))
    fresh = decide(root, "inspect_evaluation_set", parameters={"eval_set": str(suite.pk)})
    assert proof(wrapped, wrapped.result)[reference] != fresh.result["criteria_fingerprint"]


@pytest.mark.parametrize(
    ("reviewed_count", "concurrent_change"),
    [(1, None), (2, None), (2, "unrelated"), (2, "producer"), (2, "cancel"), (2, "read_revoked")],
)
def test_independent_review_covers_each_output_and_requires_presented_data(
    reviewed_count, concurrent_change
):
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Review sources")
    land.land_rows(dataset, [{"input": f"case {i}", "expected_output": str(i)} for i in range(8)])
    dataset.refresh_from_db()
    output = plans.Obligation.model_validate(
        {
            "key": "members",
            "description": "Publish independent members",
            "output_kind": "artifact",
            "operation": "partition_dataset",
            "validity": "pinned_snapshot",
        }
    )
    producer = admit_specialist(root, "Producer", obligations=[output])
    publication = decide(
        producer,
        "partition_dataset",
        parameters={
            "source_cell": str(dataset.active_cell.pk),
            "name": "Review both members",
            "recipe": {"seed": 42, "fractions": {"train": 0.75, "development": 0.25}},
        },
    )
    partition_plans.build(publication.result["partition"])
    lifecycle.reconcile(publication.pk)
    publication.refresh_from_db()
    finished = decide(
        producer,
        "finish",
        text="Published both members",
        evidence_actions=[publication.pk],
        nominations=[
            {"obligation": {"key": output.key, "revision": 1}, "actions": [publication.pk]}
        ],
    )
    assert finished.state == "succeeded", finished.result
    review = plans.Obligation.model_validate(
        {
            "key": "review",
            "description": "Review every member",
            "output_kind": "review",
            "validity": "revalidate",
            "validator_parameters": {
                "targets": [
                    {
                        "assignment_key": producer.assignment_key,
                        "assignment_revision": 1,
                        "obligation_key": output.key,
                        "obligation_revision": 1,
                    }
                ]
            },
        }
    )
    reviewer = admit_specialist(root, "Reviewer", obligations=[review], receipts=[publication.pk])
    inspections = [
        decide(
            reviewer,
            "query_dataset_version",
            parameters={
                "cell": member["cell"],
                "sql": "SELECT * FROM t LIMIT 1",
            },
        )
        for member in publication.result["members"]
    ]
    assert all(item.state == "succeeded" and item.result["source_verified"] for item in inspections)
    declaration_run = runtime.claim(reviewer.pk)
    assert declaration_run and runtime.mark_calling(declaration_run)
    plan = plans.snapshot(root)
    caller = Caller(root.project, root.event.created_at, task=root)
    request = findings.AcceptanceRequest(
        objective=root.objective_record_id,
        assignment_key=producer.assignment_key,
        assignment_revision=1,
        obligation_key=output.key,
        obligation_revision=1,
        validator=output.validator,
        actions=[publication.pk],
        validity=output.validity,
        cause="publication-check",
    )
    accepted = findings.resolve_acceptance(caller, request)
    assert accepted.payload["result"]["status"] == "accepted", accepted.payload
    stamps = {
        item["reference"]: item["fingerprint"]
        for item in accepted.payload["result"]["source_stamps"]
    }
    coverage = [
        findings.ReviewOutput(
            acceptance_id=accepted.pk,
            reference=f"cell:{item.result['cell']}",
            fingerprint=stamps[f"cell:{item.result['cell']}"],
            inspection_action=item.pk,
            verdict="supported",
        )
        for item in inspections
    ]
    decision = decision_response(
        operation="finish",
        text="Reviewed outputs",
        evidence_actions=[item.pk for item in inspections],
        review_coverage=coverage[:reviewed_count],
    )
    assert runtime.accept(declaration_run, decision, {})
    declaration_run.refresh_from_db()
    declaration = AgentAction.objects.create(
        run=declaration_run,
        operation="finish",
        state="prepared",
        arguments=declaration_run.response["calls"][0],
    )
    caller = Caller(reviewer.project, reviewer.event.created_at, task=reviewer, action=declaration)
    check = findings.AcceptanceRequest(
        objective=root.objective_record_id,
        assignment_key=reviewer.assignment_key,
        assignment_revision=1,
        obligation_key=review.key,
        obligation_revision=1,
        validator=review.validator,
        validator_parameters=review.validator_parameters,
        actions=[item.pk for item in inspections],
        validity=review.validity,
        cause="review-check",
        review=findings.ReviewDeclaration(
            reviewer_task=reviewer.pk,
            declaration_action=declaration.pk,
            coverage=coverage[:reviewed_count],
        ),
    )
    if concurrent_change == "read_revoked":
        declaration.state = "succeeded"
        declaration.save(update_fields=["state"])
        reviewer.grant["operations"] = ["inspect_receipt"]
        reviewer.save(update_fields=["grant"])
        caller = Caller(root.project, root.event.created_at, task=root)
    changed = False

    def interleave(execute, sql, params, many, context):
        nonlocal changed
        result = execute(sql, params, many, context)
        if (
            concurrent_change in {"unrelated", "producer", "cancel"}
            and not changed
            and sql.startswith('SELECT "overbae_agentrun"."packet"')
        ):
            changed = True
            if concurrent_change == "unrelated":
                updates = {"obligations": [output.model_copy(update={"key": "another"})]}
            elif concurrent_change == "cancel":
                updates = {"cancel": [producer.assignment_key]}
            else:
                definition = plans.AssignmentDefinition.model_validate(
                    plan.assignments[0].model_dump(exclude={"task_id", "state"})
                ).model_copy(update={"revision": 2, "brief": "Produce corrected evidence"})
                updates = {"assignments": [definition]}
            plans.update_assignments(
                root,
                expected_revision=plan.revision,
                reason="Changed while the reviewer inspected evidence",
                cause="review-race",
                **updates,
            )
        return result

    with connection.execute_wrapper(interleave):
        if concurrent_change in {"producer", "cancel"}:
            with pytest.raises(InputValidationError, match="scope changed"):
                findings.resolve_acceptance(caller, check)
        else:
            observed = findings.resolve_acceptance(caller, check)
            assert observed.payload["result"]["status"] == (
                "accepted"
                if reviewed_count == 2 and concurrent_change != "read_revoked"
                else "unavailable"
            ), observed.payload
    assert changed == (concurrent_change in {"unrelated", "producer", "cancel"})
    altered = findings.resolve_acceptance(
        caller,
        check.model_copy(
            update={
                "cause": "altered-review",
                "review": check.review.model_copy(
                    update={
                        "coverage": [
                            coverage[0].model_copy(update={"verdict": "unsupported"}),
                            *coverage[1:],
                        ]
                    }
                ),
            }
        ),
    )
    assert altered.payload["result"]["status"] == "unavailable", altered.payload
    assert altered.payload["result"]["reasons"][0]["code"] == "review_declaration_mismatch"
    operation = platform_operations.OPERATIONS["query_dataset_version"]
    assert not operation.inspection_stamps(
        inspections[0], {**inspections[0].result, "rows": {"items": 1}}
    )
    assert not operation.inspection_stamps(
        inspections[0], {"outputs": [f"cell:{inspections[0].result['cell']}"]}
    )


def test_native_comparison_inspection_requires_complete_paired_coverage():
    root = root_task()
    source = Dataset.objects.create(project=root.project, name="Held-out cases")
    land.land_rows(source, [{"input": "case", "expected_output": "answer"}])
    source.refresh_from_db()
    producer = admit_specialist(root, "Evaluator")
    action_id = uuid4()
    plan = NativeEvaluationPlan.objects.create(
        project=root.project,
        final_cell=source.active_cell,
        state="completed",
        request_key=f"agent-checkpoint:{action_id}",
        config={"participants": [{"key": "baseline"}, {"key": "candidate"}]},
        results={
            "comparisons": {
                "candidate": {
                    "raw": {"benchmarks": {"accuracy": {"expected": 1, "paired_decisions": 1}}}
                }
            },
            "completion": {
                "coverage": {
                    "final": {
                        "baseline": {"expected": 1, "scored": 1},
                        "candidate": {"expected": 1, "scored": 1},
                    }
                }
            },
        },
    )
    operation = platform_operations.OPERATIONS["benchmark_checkpoint"]
    publication = AgentAction.objects.create(
        id=action_id,
        run=AgentRun.objects.create(
            task=producer, step=1, state="applied", lease_until=timezone.now()
        ),
        operation="benchmark_checkpoint",
        state="succeeded",
        native_state="succeeded",
        result={"evaluation": str(plan.pk), "state": "completed", "plan": {}},
    )
    lifecycle.bind(publication)
    publication.result = operation.settle_action(publication).result
    publication.save(update_fields=["result"])
    reviewer = admit_specialist(root, "Reviewer", receipts=[publication.pk])
    reviewer.grant["operations"] = ["inspect_receipt", "read_project_records"]
    reviewer.save(update_fields=["grant"])
    reference = f"native_evaluation:{plan.pk}"
    inspection = decide(
        reviewer,
        "inspect_receipt",
        parameters={
            "action": str(publication.pk),
            "output_reference": reference,
        },
    )
    assert inspection.state == "succeeded", inspection.result
    assert inspection.result["page"]["coverage"] == plan.results["completion"]["coverage"]["final"]
    assert (
        inspection.result["page"]["comparison"] == plan.results["comparisons"]["candidate"]["raw"]
    )
    caller = Caller(root.project, timezone.now(), task=reviewer)
    checked = operation.check_acceptance(
        caller,
        publication,
        findings.OutputSelection(
            validator="execution.completed.v1",
            references=[reference],
            validity="revalidate",
        ),
    )
    assert checked.status == "accepted", checked
    assert {item.reference: item.fingerprint for item in checked.source_stamps}[
        reference
    ] == inspection.result["inspection"]["fingerprint"]
    plan.results["completion"]["coverage"]["final"]["candidate"]["scored"] = 0
    plan.save(update_fields=["results"])
    assert receipts.display(inspection, reviewer) == {"unavailable": True}
    incomplete = operation.check_acceptance(
        caller,
        publication,
        findings.OutputSelection(
            validator="execution.completed.v1",
            references=[reference],
            validity="revalidate",
        ),
    )
    assert incomplete.status == "unavailable", incomplete


def test_checkpoint_inspection_pins_the_producing_job_even_for_identical_weights():
    root = root_task()
    source = Dataset.objects.create(project=root.project, name="Training source")
    land.land_rows(source, [{"input": "case", "expected_output": "answer"}])
    source.refresh_from_db()
    producer = admit_specialist(root, "Trainer")
    actions = []
    for step in (1, 2):
        action_id = uuid4()
        job = FinetuningJob.objects.create(
            project=root.project,
            dataset=source,
            cell=source.active_cell,
            request_key=f"agent-training:{action_id}",
            base_model="fixture-base",
            status="succeeded",
            hyperparameters={"objective": "decision_cross_entropy"},
            result={
                "artifact_identity": "ab" * 32,
                "reload_verification": {
                    "decisions": 8,
                    "max_absolute_error": 0.0,
                    "tolerance": 1e-5,
                },
            },
        )
        action = AgentAction.objects.create(
            id=action_id,
            run=AgentRun.objects.create(
                task=producer, step=step, state="applied", lease_until=timezone.now()
            ),
            operation="train_model",
            state="succeeded",
            native_state="succeeded",
            result={
                "job": str(job.pk),
                "state": "succeeded",
                "plan": {},
                "checkpoint": {
                    "kind": "model",
                    "job": str(job.pk),
                    "model": job.base_model,
                    "fingerprint": "ab" * 32,
                },
            },
        )
        lifecycle.bind(action)
        actions.append(action)
    reviewer = admit_specialist(root, "Reviewer", receipts=[item.pk for item in actions])
    reviewer.grant["operations"] = ["inspect_receipt", "read_project_records"]
    reviewer.save(update_fields=["grant"])
    reference = "checkpoint:" + "ab" * 32
    inspections = [
        decide(
            reviewer,
            "inspect_receipt",
            parameters={
                "action": str(action.pk),
                "output_reference": reference,
            },
        )
        for action in actions
    ]
    assert all(item.state == "succeeded" for item in inspections), [
        item.result for item in inspections
    ]
    assert (
        inspections[0].result["inspection"]["fingerprint"]
        != inspections[1].result["inspection"]["fingerprint"]
    )
    caller = Caller(root.project, timezone.now(), task=reviewer)
    operation = platform_operations.OPERATIONS["train_model"]
    with CaptureQueriesContext(connection) as queries:
        checked = operation.check_acceptance(
            caller,
            actions[0],
            findings.OutputSelection(
                validator="artifact.retained.v1",
                references=[reference],
                validity="revalidate",
            ),
        )
        displayed = receipts.display(inspections[0], reviewer)
    assert checked.status == "accepted", checked
    assert {item.reference: item.fingerprint for item in checked.source_stamps}[
        reference
    ] == inspections[0].result["inspection"]["fingerprint"]
    assert displayed == inspections[0].result
    assert not any(
        query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for query in queries
    )
    execution = decide(
        reviewer,
        "inspect_receipt",
        parameters={
            "action": str(actions[0].pk),
            "output_reference": f"training_run:{actions[0].result['job']}",
        },
    )
    assert execution.state == "succeeded", execution.result
    stamps = platform_operations.OPERATIONS["inspect_receipt"].inspection_stamps(
        execution, execution.result
    )
    assert set(stamps) == {f"training_run:{actions[0].result['job']}"}
    FinetuningJob.objects.filter(pk=actions[0].result["job"]).update(
        result={"artifact_identity": "ab" * 32}
    )
    assert receipts.display(inspections[0], reviewer) == {"unavailable": True}
    assert receipts.display(inspections[1], reviewer) == inspections[1].result


@pytest.mark.parametrize("mode", ["preview", "publish"])
def test_native_output_inspection_requires_complete_current_facts_without_write_authority(mode):
    root = root_task()
    source = Dataset.objects.create(project=root.project, name="Preparation source")
    land.land_rows(source, [{"input": "case", "expected_output": "answer"}])
    source.refresh_from_db()
    producer = admit_specialist(root, "Producer")
    publication = decide(
        producer,
        "prepare_dataset",
        parameters={
            "source_cell": str(source.active_cell.pk),
            "source_fingerprint": source.active_cell.fingerprint,
            "name": "Inspect prepared rows",
            "mode": mode,
            "python": "import sys\nopen(sys.argv[2], 'w').write(open(sys.argv[1]).read())\n",
            "output_schema": {"source_row": "integer"},
        },
    )
    assert publication.state == "succeeded", publication.result
    reference = f"pipeline_run:{publication.result['run']}"
    reviewer = admit_specialist(root, "Reviewer", receipts=[publication.pk])
    reviewer.grant["operations"] = ["inspect_receipt", "read_project_records"]
    reviewer.save(update_fields=["grant"])
    incomplete = decide(
        reviewer,
        "inspect_receipt",
        parameters={
            "action": str(publication.pk),
            "output_reference": reference,
        },
    )
    assert incomplete.state == "failed" and not incomplete.retained.get("output_inspection")
    workbench.execute(publication.result["run"], script_executor=pipeline_runner.execute_script)
    lifecycle.reconcile(publication.pk)
    publication.refresh_from_db()
    assert publication.native_state == "succeeded", publication.result
    inspection = decide(
        reviewer,
        "inspect_receipt",
        parameters={
            "action": str(publication.pk),
            "output_reference": reference,
        },
    )
    assert inspection.state == "succeeded", inspection.result
    assert inspection.result["page"]["run"] == publication.result["run"]
    assert inspection.result["page"]["steps"][0]["output_rows"] == 1
    stamp = platform_operations.OPERATIONS["inspect_receipt"].inspection_stamps
    assert stamp(inspection, inspection.result) == {
        reference: inspection.result["inspection"]["fingerprint"]
    }
    assert not stamp(inspection, {**inspection.result, "page": {"run": publication.result["run"]}})
    assert not stamp(
        inspection,
        {
            **inspection.result,
            "inspection": {
                "reference": reference,
                "fingerprint": "f" * 64,
            },
        },
    )
    retained = dict(inspection.retained)
    caller = Caller(root.project, timezone.now(), task=reviewer)
    with CaptureQueriesContext(connection) as queries:
        displayed = receipts.display(inspection, reviewer)
        checked = platform_operations.OPERATIONS["prepare_dataset"].check_acceptance(
            caller,
            publication,
            findings.OutputSelection(
                validator="execution.completed.v1", references=[reference], validity="revalidate"
            ),
        )
    assert displayed == inspection.result
    assert checked.status == "accepted", checked
    assert {item.reference: item.fingerprint for item in checked.source_stamps}[
        reference
    ] == inspection.result["inspection"]["fingerprint"]
    assert not any(
        query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for query in queries
    )
    inspection.refresh_from_db()
    assert inspection.retained == retained
    assert not receipts.display(incomplete, reviewer).get("inspection")
    sliced = decide(
        reviewer,
        "inspect_receipt",
        parameters={
            "action": str(publication.pk),
            "output_reference": reference,
            "value_path": "/steps/0/output_rows",
        },
    )
    assert sliced.state == "succeeded", sliced.result
    assert sliced.result["value_chunk"] == "1"
    assert not stamp(sliced, sliced.result)
    assert receipts.display(sliced, reviewer) == sliced.result
    assert (
        observations.readback("inspect_receipt", str(sliced.pk), sliced.result, sliced.arguments)[
            "output_reference"
        ]
        == reference
    )
    chunks, offset = [], 0
    while offset is not None:
        page = platform_operations.execute(
            "inspect_receipt",
            caller,
            {"action": str(sliced.pk), "value_path": "", "value_offset": offset},
        )
        chunks.append(page["value_chunk"])
        offset = page["next_value_offset"]
    assert json.loads("".join(chunks)) == inspection.result["page"]
    if mode == "publish":
        boundary = DataPartitionPlan.objects.create(
            project=root.project,
            name="Sealed output",
            request_key="seal-inspected-output",
            source_cell=source.active_cell,
            source_fingerprint=source.active_cell.fingerprint,
            state="completed",
        )
        sealed = boundary.members.create(role="final", cell_id=publication.result["cell"])
        assert receipts.display(inspection, reviewer) == {"unavailable": True}
        assert receipts.display(sliced, reviewer) == {"unavailable": True}
        unavailable = platform_operations.OPERATIONS["prepare_dataset"].check_acceptance(
            caller,
            publication,
            findings.OutputSelection(
                validator="execution.completed.v1",
                references=[reference],
                validity="revalidate",
            ),
        )
        assert unavailable.status == "unavailable", unavailable
        sealed.delete()
    reviewer.grant["operations"] = ["inspect_receipt"]
    reviewer.save(update_fields=["grant"])
    assert receipts.display(inspection, reviewer) == {"unavailable": True}
    reviewer.grant["operations"].append("read_project_records")
    reviewer.save(update_fields=["grant"])
    rows.frame_path(source.active_cell).write_bytes(b"changed source bytes")
    assert receipts.display(inspection, reviewer) == {"unavailable": True}


@pytest.mark.parametrize("holdout_role", ["development", "final"])
def test_artifact_acceptance_verifies_each_native_output_without_dispatch_or_writes(holdout_role):
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Partition sources")
    land.land_rows(dataset, [{"input": f"case {i}", "expected_output": str(i)} for i in range(8)])
    dataset.refresh_from_db()
    child = admit_specialist(root, "Data")
    action = decide(
        child,
        "partition_dataset",
        parameters={
            "source_cell": str(dataset.active_cell.pk),
            "name": "Independent members",
            "recipe": {"seed": 42, "fractions": {"train": 0.75, holdout_role: 0.25}},
        },
    )
    assert action.state == "succeeded", action.result
    obligation = plans.Obligation.model_validate(
        {
            "key": "partition",
            "description": "Retain independent dataset members",
            "output_kind": "artifact",
            "operation": "partition_dataset",
            "validity": "pinned_snapshot",
        }
    )
    request = findings.AcceptanceRequest.model_validate(
        {
            "objective": str(child.objective_record_id),
            "assignment_key": child.assignment_key,
            "assignment_revision": child.assignment_revision,
            "obligation_key": obligation.key,
            "obligation_revision": 1,
            "validator": obligation.validator,
            "actions": [str(action.pk)],
            "validity": obligation.validity,
            "cause": "partition-completed",
        }
    )
    caller = Caller(child.project, child.event.created_at, task=child)
    incomplete = findings.operation_evidence(caller, request, obligation)
    assert incomplete.status == "unavailable", incomplete
    partition_plans.build(action.result["partition"])
    lifecycle.reconcile(action.pk)
    action.refresh_from_db()
    assert action.native_state == "succeeded", action.result
    with CaptureQueriesContext(connection) as queries:
        accepted = findings.operation_evidence(caller, request, obligation)
    assert accepted.status == "accepted" and len(accepted.outputs) == 2, accepted
    assert receipts.evidence_source(child, action, allow_outputs=True).pk == action.pk
    visible = records.visible_outputs(caller, {"artifact": accepted.outputs})
    assert len(visible["artifact"]) == (1 if holdout_role == "final" else 2)
    assert not any(
        query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for query in queries
    )
    second = decide(
        child,
        "partition_dataset",
        parameters={
            "source_cell": str(dataset.active_cell.pk),
            "name": "Another independent split",
            "recipe": {"seed": 19, "fractions": {"train": 0.75, holdout_role: 0.25}},
        },
    )
    partition_plans.build(second.result["partition"])
    lifecycle.reconcile(second.pk)
    second.refresh_from_db()
    selected = [accepted.outputs[0], f"cell:{second.result['members'][0]['cell']}"]
    combined = findings.operation_evidence(
        caller,
        request.model_copy(update={"actions": [action.pk, second.pk], "references": selected}),
        obligation,
    )
    assert combined.status == "accepted" and set(combined.outputs) == set(selected), combined
    plan = DataPartitionPlan.objects.get(pk=action.result["partition"])
    changed = plan.members.select_related("cell").get(role="train").cell
    path = rows.frame_path(changed)
    path.write_bytes(b"changed published bytes")
    failed = findings.operation_evidence(caller, request, obligation)
    assert failed.status == "unavailable", failed
    remaining = next(
        reference for reference in accepted.outputs if reference != f"cell:{changed.pk}"
    )
    independent = findings.operation_evidence(
        caller, request.model_copy(update={"references": [remaining]}), obligation
    )
    assert independent.status == "accepted" and independent.outputs == [remaining], independent
    action.retained["native_migration"] = {"disposition": "unavailable"}
    action.save(update_fields=["retained"])
    historical = findings.operation_evidence(
        caller, request.model_copy(update={"references": [remaining]}), obligation
    )
    assert (
        historical.status == "unavailable"
        and historical.reasons[0].code == "historical_authority_unavailable"
    )


def admit_specialist(root, name, *, obligations=(), receipts=(), agent=None):
    current = plans.snapshot(root)
    key = name.lower()
    definition = plans.AssignmentDefinition(
        key=key,
        agent_id=(agent or bot(root, name)).pk,
        brief="Inspect the assigned evidence",
        scope=plans.AssignmentScope(
            operations=root.grant.get("operations") or list(platform_operations.OPERATIONS),
            limits={},
            decision_allowance=8,
            max_children=0,
            receipt_bindings=list(receipts),
        ),
        obligation_ids=[
            plans.AssignmentRef(key=item.key, revision=item.revision) for item in obligations
        ],
    )
    updated = plans.update_assignments(
        root,
        expected_revision=current.revision,
        assignments=[definition],
        obligations=obligations,
        reason="Assign the evidence producer",
        cause=f"assign:{key}",
    )
    return tasks.admit_assignment(
        root, plans.AssignmentRef(key=key, revision=1), expected_plan=updated.revision
    )


def root_task():
    user = make_user()
    project = make_project(member=user)
    return tasks.submit_request(project, user, text="Measure two populations", request_key="plan")


def bot(root, name):
    return ManagedAgent.objects.create(
        project=root.project,
        created_by=root.created_by,
        name=name,
        goal="Report verified inventory",
        request_key=name,
        fingerprint="a" * 64,
    )


def decide(task, operation, **fields):
    if operation not in decision_contracts.COORDINATION_FIELDS and operation not in {
        op.name for op in decision_contracts.selected_operations(task)
    }:
        discovery = decide(task, "describe_operation", text=operation)
        assert discovery.state == "succeeded", discovery.result
    run = runtime.claim(task.pk)
    assert run and runtime.mark_calling(run)
    assert runtime.accept(run, decision_response(operation=operation, **fields), {})
    runtime.apply(run)
    run.refresh_from_db()
    return run.action


def test_context_pressure_keeps_the_assignment_and_its_owned_obligations():
    root = root_task()
    payload = assignment_snapshot()
    payload["assignments"] = payload["assignments"][:2]
    payload["obligations"] = payload["obligations"][:2]
    for definition in payload["assignments"]:
        definition["agent_id"] = str(bot(root, definition["key"]).pk)
        definition["brief"] = "観" * 1000
    owned = payload["assignments"][1]
    owned["obligation_ids"] = [{"key": "inventory", "revision": 1}]
    payload["obligations"][1]["key"] = "inventory"
    payload["obligations"][1]["description"] = "Inspect the available datasets " * 16
    plan = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=payload["assignments"],
        obligations=payload["obligations"],
        reason="Inspect independent sources",
        cause="context",
    )
    child = tasks.admit_assignment(
        root, plans.AssignmentRef(key="right", revision=1), expected_plan=plan.revision
    )
    packet = runtime.packet(child, limit=1800)
    assert observations.size(packet) <= 1800
    shared = packet["shared_plan"]
    assert shared["revision"] == plans.snapshot(root).revision
    assert shared["your_assignment"] == "right"
    assert shared["assignments"][0]["key"] == "right"
    assert shared["assignments"][0]["revision"] == 1
    assert shared["obligations"][0]["key"] == "inventory"
    assert shared["obligations"][0]["revision"] == 1
    assert shared["inspect_plan"] == {"operation": "inspect_plan"}
    claim = runtime.claim(child.pk)
    assert claim.packet["assignment_contract"] == plans.execution_fingerprint(child)


@pytest.mark.parametrize("same_role", [False, True])
def test_independent_review_requires_each_producer_and_a_distinct_agent(same_role):
    root = root_task()
    producers, sources, accepted = [], [], []
    for name, kind in (("Data", "dataset"), ("Models", "model")):
        obligation = plans.Obligation(
            key=name.lower(),
            description="Inspect inventory",
            output_kind="read",
            operation="read_project_records",
            argument_constraints={"kind": kind},
            validity="revalidate",
        )
        producer = admit_specialist(root, name, obligations=[obligation])
        source = decide(producer, "read_project_records", parameters={"kind": kind})
        result = decide(
            producer,
            "finish",
            text="Inventory inspected",
            nominations=[
                {
                    "obligation": {"key": obligation.key, "revision": 1},
                    "actions": [source.pk],
                }
            ],
        )
        assert result.state == "succeeded", result.result
        producers.append(producer)
        sources.append(source)
        accepted.append(producer.objective_record.events.get(pk=result.result["acceptances"][0]))
    review = plans.Obligation(
        key="review",
        description="Review both independent inventories",
        output_kind="review",
        validity="revalidate",
        validator_parameters={
            "targets": [
                {
                    "assignment_key": producer.assignment_key,
                    "assignment_revision": 1,
                    "obligation_key": producer.assignment_key,
                    "obligation_revision": 1,
                }
                for producer in producers
            ]
        },
    )
    reviewer = admit_specialist(
        root,
        "Reviewer",
        obligations=[review],
        receipts=[source.pk for source in sources],
        agent=producers[0].agent if same_role else None,
    )
    inspections = [
        decide(reviewer, "inspect_receipt", parameters={"action": str(source.pk)})
        for source in sources
    ]
    assert all(item.state == "succeeded" for item in inspections)
    coverage = [
        {
            "acceptance_id": event.pk,
            "reference": f"action:{source.pk}",
            "fingerprint": findings.read_stamp(source),
            "inspection_action": inspection.pk,
            "verdict": "supported",
        }
        for event, source, inspection in zip(accepted, sources, inspections, strict=True)
    ]
    for count in (1, 2):
        result = decide(
            reviewer,
            "finish",
            text="Inventories reviewed",
            review_coverage=coverage[:count],
            nominations=[
                {
                    "obligation": {"key": "review", "revision": 1},
                    "actions": [item.pk for item in inspections[:count]],
                }
            ],
        )
        assert result.state == ("succeeded" if count == 2 and not same_role else "failed"), (
            result.result
        )
        evidence = root.objective_record.events.filter(
            kind="acceptance_recorded", payload__request__obligation_key="review"
        ).latest("pk")
        assert (evidence.payload["result"]["status"] == "accepted") == (
            count == 2 and not same_role
        )
        if same_role:
            assert evidence.payload["result"]["reasons"][0]["code"] == "dependent_reviewer"


def test_lead_discovers_delegated_output_contracts_without_execution_authority():
    root = root_task()
    trainer = bot(root, "Trainer")
    found = decide(root, "search_tools", parameters={"tool_id": "native:train_model"})
    assert found.state == "succeeded", found.result
    contract = found.result["tools"][0]
    assert contract["invoke"] == {
        "assign_operation": "train_model",
        "eligible_agents": [str(trainer.pk)],
    }
    assert {item["id"] for item in contract["acceptance_validators"]} == {
        "artifact.retained.v1",
        "execution.completed.v1",
        "proposal.pinned.v1",
        "launch.accepted.v1",
    }
    assert "cell" in contract["input_schema"]["properties"]
    assert "train_model" not in {op["name"] for op in runtime.packet(root)["operations"]}
    root.grant["operations"] = ["read_project_records", "search_tools"]
    root.save(update_fields=["grant"])
    unavailable = decide(root, "search_tools", parameters={"tool_id": "native:train_model"})
    assert unavailable.state == "failed"
    assert receipts.display(found, root) == {"unavailable": True}


def test_builtin_specialists_handoff_evidence_without_sharing_write_authority(
    trace_collector, fake_llm
):
    root = root_task()
    roles = {a.specialty: a for a in managed_agents.install_specialists(root.project)}

    def admit_role(key, specialty, operations, bindings=()):
        current = plans.update_assignments(
            root,
            expected_revision=plans.snapshot(root).revision,
            assignments=[
                {
                    "key": key,
                    "agent_id": roles[specialty].pk,
                    "brief": "Inspect project signals",
                    "scope": {
                        "operations": operations,
                        "limits": {"max_steps": 30},
                        "decision_allowance": 6,
                        "max_children": 0,
                        "receipt_bindings": list(bindings),
                    },
                }
            ],
            reason="Inspect source evidence",
            cause=key,
        )
        return tasks.admit_assignment(
            root, plans.AssignmentRef(key=key, revision=1), expected_plan=current.revision
        )

    tracing = admit_role("trace", "tracing", ["inspect_signals", "train_model"])
    fake_llm.on(
        lambda request: request.is_agent_turn,
        json.dumps(
            {
                "decision": {
                    "kind": "train_model",
                    "parameters": {},
                    "handled_inputs": [],
                    "repair_action": None,
                }
            }
        ),
    )
    runtime.advance(tracing.pk)
    refused = tracing.runs.latest("step")
    assert (
        refused.state == "invalid_response" and not AgentAction.objects.filter(run=refused).exists()
    )
    assert "train_model" not in refused.packet["decision_contract"]["operations"]
    source = decide(tracing, "inspect_signals", parameters={})
    assert source.state == "succeeded", source.result
    finished = decide(
        tracing, "finish", text="Inspected available signals", evidence_actions=[source.pk]
    )
    assert finished.state == "succeeded", finished.result
    private = decide(root, "read_project_records", parameters={"kind": "dataset"})
    data = admit_role(
        "data", "data", ["inspect_receipt", "inspect_signals", "read_project_records"], [source.pk]
    )
    reopened = decide(data, "inspect_receipt", parameters={"action": str(source.pk)})
    assert reopened.state == "succeeded" and reopened.result["id"] == str(source.pk)
    denied = decide(data, "inspect_receipt", parameters={"action": str(private.pk)})
    assert denied.state == "failed", denied.result
    assert not data.predecessors.exists()


@pytest.mark.parametrize("producer_finished", [False, True])
@pytest.mark.parametrize("turnover", [False, True])
def test_graph_publication_is_an_exact_accepted_artifact_and_scoped_handoff(
    producer_finished, turnover
):
    root = root_task()
    dataset = Dataset.objects.create(project=root.project, name="Recorded source")
    ref = f"dataset:{dataset.pk}"
    obligation = plans.Obligation(
        key="interpretation",
        description="Retain a cited finding",
        output_kind="artifact",
        operation="publish_graph_interpretation",
        validity="revalidate",
        validator_parameters={"artifact_kind": "graph_interpretation"},
    )
    producer = admit_specialist(root, "Producer", obligations=[obligation])
    node = graph_memory.observed_nodes(root.project, [ref])[ref]
    publication = decide(
        producer,
        "publish_graph_interpretation",
        parameters={
            "subject": ref,
            "claim": "The source is registered",
            "limitations": "Rows not inspected",
            "evidence": [{"reference": ref, "fingerprint": node.fingerprint}],
        },
    )
    assert publication.state == "succeeded", publication.result
    output = f"graph_interpretation:{publication.result['interpretation']}"
    acceptance = findings.resolve_acceptance(
        Caller(root.project, timezone.now(), task=root),
        findings.AcceptanceRequest(
            objective=root.objective_record_id,
            assignment_key=producer.assignment_key,
            assignment_revision=1,
            obligation_key=obligation.key,
            obligation_revision=1,
            validator=obligation.validator,
            validator_parameters=obligation.validator_parameters,
            actions=[publication.pk],
            validity=obligation.validity,
            cause="published",
        ),
    )
    assert acceptance.payload["result"]["outputs"] == [output]
    if producer_finished:
        finished = decide(
            producer,
            "finish",
            text="Retained the source finding",
            evidence_actions=[publication.pk],
            nominations=[
                {
                    "obligation": {"key": obligation.key, "revision": 1},
                    "actions": [publication.pk],
                }
            ],
        )
        assert finished.state == "succeeded", finished.result
    if turnover:
        objective = root.objective_record
        tasks.end_episode(root, reason="turnover", summary="Continue in a new episode")
        event = objectives.record_input(
            objective,
            task=root,
            key="continue",
            kind="external_input",
            payload={"text": "Continue"},
        )
        root = objectives.admit_episode(objective, input_event=event)
        retained = outcomes.retain_completed_work(root, {"completion": "partial"})
        assert retained["outputs"]["artifact"] == [output]
    reviewer = admit_specialist(root, "Reader", receipts=[publication.pk])
    reviewer.grant["operations"] = [
        "inspect_receipt",
        "read_project_records",
        "inspect_graph_memory",
        "inspect_handoff",
    ]
    reviewer.save(update_fields=["grant"])
    inspected = decide(
        reviewer,
        "inspect_receipt",
        parameters={
            "action": str(publication.pk),
            "output_reference": output,
        },
    )
    assert inspected.state == "succeeded", inspected.result
    assert inspected.result["page"]["limitations"] == "Rows not inspected"
    stamps = {
        s["reference"]: s["fingerprint"] for s in acceptance.payload["result"]["source_stamps"]
    }
    assert inspected.result["inspection"]["fingerprint"] == stamps[output]
    handoff = platform_operations.execute(
        "inspect_handoff",
        Caller(root.project, timezone.now(), task=reviewer),
        {"producer": str(producer.pk)},
    )
    published = next(item for item in handoff["sources"] if item["action"] == str(publication.pk))
    assert published["outputs"][0]["reference"] == output
    assert published["outputs"][0]["reads"] == [
        {
            "operation": "inspect_receipt",
            "parameters": {"action": str(publication.pk), "output_reference": output},
        }
    ]
    unrelated = admit_specialist(root, "Unrelated")
    denied = decide(
        unrelated,
        "inspect_receipt",
        parameters={
            "action": str(publication.pk),
            "output_reference": output,
        },
    )
    assert denied.state == "failed", denied.result
    hidden = platform_operations.execute(
        "inspect_graph_memory",
        Caller(root.project, timezone.now(), task=unrelated),
        {
            "reference": ref,
            "view": "interpretations",
        },
    )
    assert hidden["entries"] == []
    reopened = decide(
        reviewer,
        "inspect_receipt",
        parameters={"action": str(inspected.pk)},
    )
    assert reopened.state == "succeeded", reopened.result
    assert reopened.retained.get("output_inspection") == inspected.retained["output_inspection"]
    completion = decide(
        reviewer,
        "finish",
        text="Inspected the retained finding",
        evidence_actions=[str(reopened.pk)],
    )
    assert completion.state == "succeeded", completion.result
    assert completion.result["evidence"] == [f"action:{reopened.pk}"]
    root.grant["operations"] = ["inspect_receipt", "read_project_records"]
    root.save(update_fields=["grant"])
    notices = objectives.offered_inputs(root)["items"]
    notice = next(
        item for item in notices if item["input"].get("producer_task") == str(reviewer.pk)
    )
    assert notice["input"]["summary"] == "Inspected the retained finding"
    dataset.delete()
    notices = objectives.offered_inputs(root)["items"]
    notice = next(
        item for item in notices if item["input"].get("producer_task") == str(reviewer.pk)
    )
    assert notice["input"].get("unavailable") and "summary" not in notice["input"]


@pytest.mark.parametrize("fault", [None, "content", "arguments", "reference"])
def test_retained_draft_proof_is_readable_without_authoring_and_rejects_changes(fault):
    root = root_task()
    producer = admit_specialist(root, "Designer")
    draft = decide(
        producer,
        "propose_evaluation",
        parameters={
            "name": "Recorded output quality",
            "description": "Check recorded replies",
            "criteria": [
                {
                    "name": "Delivered",
                    "type": "deterministic",
                    "source": "def evaluate(span):\n    return float(bool(span.output))",
                }
            ],
        },
    )
    assert draft.state == "succeeded", draft.result
    reference = f"action:{draft.pk}"
    reader = admit_specialist(root, "Reader", receipts=[draft.pk])
    reader.grant["operations"] = ["inspect_receipt", "read_project_records", "inspect_handoff"]
    reader.save(update_fields=["grant"])
    if fault == "content":
        draft.result["plan"]["criteria"][0]["source"] = "def evaluate(span):\n    return 1.0"
        draft.save(update_fields=["result"])
    elif fault == "arguments":
        draft.arguments["validated_parameters"]["description"] = "A different deliverable"
        draft.save(update_fields=["arguments"])
    elif fault == "reference":
        reference = f"action:{uuid4()}"
    else:
        # Publishing a same-named suite later does not alter the immutable draft.
        EvalSet.objects.create(project=root.project, name=draft.result["plan"]["name"])
    inspected = decide(
        reader,
        "inspect_receipt",
        parameters={"action": str(draft.pk), "output_reference": reference},
    )
    if fault:
        assert inspected.state == "failed", inspected.result
        return
    assert inspected.state == "succeeded", inspected.result
    assert inspected.result["page"] == draft.result["plan"]
    caller = Caller(root.project, timezone.now(), task=reader)
    handoff = platform_operations.execute("inspect_handoff", caller, {"producer": str(producer.pk)})
    source = next(item for item in handoff["sources"] if item["action"] == str(draft.pk))
    assert source["outputs"][0]["reads"] == [
        {
            "operation": "inspect_receipt",
            "parameters": {"action": str(draft.pk), "output_reference": reference},
        }
    ]
    finished = decide(
        reader, "finish", text="Inspected the design", evidence_actions=[inspected.pk]
    )
    assert finished.state == "succeeded", finished.result
    assert finished.result["evidence"] == [f"action:{inspected.pk}"]


def test_proposal_objective_prevents_publication_across_assignment_and_episode_turnover():
    user = make_user()
    project = make_project(member=user)
    root = tasks.submit_request(
        project,
        user,
        text="Propose grading criteria",
        request_key="proposal",
        deliverable="proposal",
    )
    for index in range(2):
        specialist = admit_specialist(root, f"Designer-{index}")
        assert specialist.grant["deliverable"] == "answer"
        action = decide(
            specialist,
            "publish_evaluation_set",
            parameters={
                "name": "Proposed criteria",
                "description": "A draft only",
                "criteria": [
                    {
                        "name": "Delivered",
                        "type": "deterministic",
                        "source": "def evaluate(span):\n    return float(bool(span.output))",
                    }
                ],
            },
        )
        assert action.state == "succeeded" and action.result["state"] == "proposed"
        assert not EvalSet.objects.filter(project=project).exists()
        assert not action.native_state
        if index == 0:
            objective = root.objective_record
            tasks.end_episode(root, reason="turnover", summary="Continue the proposal")
            event = objectives.record_input(
                objective,
                task=root,
                key="continue-proposal",
                kind="input_received",
                payload={"text": "Continue reviewing the proposal"},
            )
            root = objectives.admit_episode(objective, input_event=event)


@pytest.mark.parametrize("boundary", ["plan", "admission"])
@pytest.mark.parametrize("restriction", ["operations", "families", "max_children"])
def test_assignment_authority_rechecks_the_current_controller_grant(boundary, restriction):
    root = root_task()
    definition = plans.AssignmentDefinition(
        key="bounded",
        agent_id=bot(root, "Reader").pk,
        brief="Inspect the current inventory",
        scope=plans.AssignmentScope(
            operations=["read_project_records"],
            limits={"max_steps": 30},
            decision_allowance=4,
            max_children=0,
        ),
    )
    if boundary == "admission":
        plans.update_assignments(
            root, expected_revision=0, assignments=[definition], reason="Inspect", cause="allowed"
        )
    previous = plans.snapshot(root).model_dump(mode="json")
    original = dict(root.grant)
    root.grant = {**root.grant, restriction: 0 if restriction == "max_children" else []}
    root.save(update_fields=["grant"])
    with pytest.raises(InputValidationError):
        if boundary == "plan":
            plans.update_assignments(
                root,
                expected_revision=0,
                assignments=[definition],
                reason="Inspect",
                cause="narrowed",
            )
        else:
            tasks.admit_assignment(
                root,
                plans.AssignmentRef(key="bounded", revision=1),
                expected_plan=previous["revision"],
            )
    assert plans.snapshot(root).model_dump(mode="json") == previous and not root.children.exists()
    root.grant = original
    root.save(update_fields=["grant"])
    if boundary == "plan":
        plans.update_assignments(
            root, expected_revision=0, assignments=[definition], reason="Inspect", cause="restored"
        )
    accepted = tasks.admit_assignment(
        root,
        plans.AssignmentRef(key="bounded", revision=1),
        expected_plan=plans.snapshot(root).revision,
    )
    assert accepted.grant["operations"] == ["read_project_records"]


@pytest.mark.parametrize("state", ["cancelled", "superseded"])
def test_retired_assignment_does_not_claim_current_obligation_after_replanning(state):
    payload = assignment_snapshot()
    first, second, _ = payload["assignments"]
    first["state"] = state
    payload["obligations"][0]["revision"] = 2
    second["obligation_ids"].append({"key": "left", "revision": 2})
    plan = plans.PlanSnapshot.model_validate(payload)
    assert plans.obligation_owner(plan, plans.AssignmentRef(key="left", revision=2)).key == "right"
    assert plans.obligation_owner(plan, plans.AssignmentRef(key="left", revision=1)) is None


def test_new_dependency_pins_the_unique_producer_for_the_requested_output():
    root = root_task()
    snapshot = assignment_snapshot()
    for definition in snapshot["assignments"]:
        definition["agent_id"] = str(bot(root, definition["key"]).pk)
    assignment = snapshot["assignments"][-1]
    del assignment["prerequisites"][0]["assignment"]
    plan = plans.update_assignments(
        root,
        expected_revision=0,
        assignments=snapshot["assignments"],
        obligations=snapshot["obligations"],
        reason="Consume a known output",
        cause="resolve-owner",
    )
    child = next(item for item in plan.assignments if item.key == "consumer")
    assert child.prerequisites[0].assignment == plans.AssignmentRef(key="left", revision=1)
    assert child.input_bindings[0].prerequisite == child.prerequisites[0]
