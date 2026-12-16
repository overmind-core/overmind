import json

from jsonschema import Draft202012Validator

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
    invocation = platform_operations.OPERATIONS.get(operation)
    if calls or invocation:
        if not calls:
            calls = [{"operation": operation, "parameters": parameters or {}}]
        model = decision_contracts.response_model(
            [platform_operations.OPERATIONS[item["operation"]] for item in calls]
        )
        value = {
            "kind": "calls",
            "calls": [
                {"kind": item["operation"], "parameters": item.get("parameters") or {}}
                for item in calls
            ],
            **fields,
        }
    else:
        model = decision_contracts.response_model([])
        value = {"kind": operation, **fields}
    native = model.model_validate({"decision": value}).model_dump(mode="json", by_alias=True)
    schema = model.model_json_schema(by_alias=True)
    schema["$defs"]["DecisionJSONValue"] = decision_contracts.JSON_VALUE

    def encode(schema, value):
        while isinstance(schema, dict) and "$ref" in schema:
            schema = definitions[schema["$ref"].rsplit("/", 1)[-1]]
        if schema is True or schema == {}:
            schema = decision_contracts.JSON_VALUE
        if "anyOf" in schema:
            choice = next(
                choice
                for choice in schema["anyOf"]
                if Draft202012Validator({**choice, "$defs": definitions}).is_valid(value)
            )
            return encode(choice, value)
        if schema.get("type") == "object":
            if "properties" not in schema and schema.get("additionalProperties") is not False:
                return {
                    "entries": [
                        {"key": key, "value": encode(schema.get("additionalProperties", {}), item)}
                        for key, item in value.items()
                    ]
                }
            return {key: encode(schema["properties"][key], item) for key, item in value.items()}
        if schema.get("type") == "array":
            return [encode(schema["items"], item) for item in value]
        return value

    definitions = schema["$defs"]
    return encode(schema, native)


def select_operation(fake_llm, task, operation):
    if operation in decision_contracts.COORDINATION_FIELDS or operation in {
        op.name for op in decision_contracts.selected_operations(task)
    }:
        return
    fake_llm.on(
        lambda request: request.schema_name == "AgentDecision",
        json.dumps(decision_response(operation="describe_operation", text=operation)),
    )
    runtime.advance(task.pk)
    assert task.runs.latest("step").action.state == "succeeded"
