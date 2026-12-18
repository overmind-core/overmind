import json

from pydantic_core import to_jsonable_python

from overbae.services import platform_operations
from overbae.services.agents import decision_contracts, plans, runtime, tasks
from overbae.services.agents.contracts import TaskLimits


def assignment_definition(
    controller,
    agent,
    *,
    key,
    brief,
    operations=None,
    obligation_ids=(),
    receipt_bindings=(),
    prerequisites=(),
    decision_allowance=4,
    max_children=0,
):
    return plans.AssignmentDefinition(
        key=key,
        agent_id=agent.pk,
        brief=brief,
        parent_assignment=plans.AssignmentRef(
            key=controller.assignment_key, revision=controller.assignment_revision
        )
        if controller.assignment_key
        else None,
        scope=plans.AssignmentScope(
            operations=operations
            if operations is not None
            else controller.grant.get("operations", list(platform_operations.OPERATIONS)),
            limits={
                key: controller.grant[key]
                for key in TaskLimits.model_fields
                if key in controller.grant
            },
            decision_allowance=decision_allowance,
            max_children=max_children,
            receipt_bindings=list(receipt_bindings),
        ),
        obligation_ids=list(obligation_ids),
        prerequisites=list(prerequisites),
    )


def plan_decision(controller, *assignments, obligations=()):
    return {
        "operation": "revise_plan",
        "expected_plan_revision": plans.snapshot(controller).revision,
        "assignments": [item.model_dump(mode="json") for item in assignments],
        "obligations": [
            plans.Obligation.model_validate(item).model_dump(mode="json") for item in obligations
        ],
        "text": "Assign scoped work",
    }


def record_plan(task, *, description="Read the requested records"):
    if plans.snapshot(task).revision:
        return plans.snapshot(task)
    return plans.update_assignments(
        task,
        expected_revision=0,
        obligations=[
            {
                "key": "read",
                "description": description,
                "required": False,
                "output_kind": "read",
                "operation": "read_project_records",
                "validity": "revalidate",
            }
        ],
        reason=description,
        cause="plan",
    )


def admit_assignment(controller, definition, *, obligations=()):
    updated = plans.update_assignments(
        controller,
        expected_revision=plans.snapshot(controller).revision,
        assignments=[definition],
        obligations=list(obligations),
        reason="Assign scoped work",
        cause=f"assign:{definition.key}:{definition.revision}",
    )
    return tasks.admit_assignment(
        controller,
        plans.AssignmentRef(key=definition.key, revision=definition.revision),
        expected_plan=updated.revision,
    )


def decision_response(*, operation, parameters=None, calls=None, **fields):
    calls = calls or [{"operation": operation, "parameters": parameters or {}}]
    result = []
    for index, item in enumerate(calls):
        name = item["operation"]
        arguments = {
            **(fields if index == 0 else {}),
            **item.get("parameters", {}),
            **{k: v for k, v in item.items() if k not in ("operation", "parameters")},
        }
        arguments = to_jsonable_python(arguments)
        if name in {"revise_plan", "continue_assignment"}:
            for assignment in arguments.get("assignments", []):
                assignment.get("scope", {}).pop("decision_allowance", None)
        result.append(
            {
                "id": f"call_{index}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        )
    return {"content": None, "tool_calls": result}


def select_operation(fake_llm, task, operation):
    if operation in decision_contracts.COORDINATION_FIELDS or operation in {
        op.name for op in decision_contracts.selected_operations(task)
    }:
        return
    fake_llm.on(
        lambda request: request.is_agent_turn,
        decision_response(operation="describe_operation", text=operation),
    )
    runtime.advance(task.pk)
    assert task.runs.latest("step").action.state == "succeeded"
