from uuid import UUID

from django.db.models import Q
from pydantic import Field

from overbae.core.errors import InputValidationError
from overbae.models import AgentAction, AgentTask
from overbae.services.agents import plans, receipts, tasks
from overbae.services.platform_operations import records
from overbae.services.platform_operations.contracts import Arguments, Operation, Result


class Handoff(Arguments):
    producer: UUID
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=25)


class Read(Result):
    operation: str
    parameters: dict


class Output(Result):
    kind: str
    reference: str
    resource: str
    reads: list[Read]
    required_readers: list[str] | None = None
    file: dict | None = None


class Source(Result):
    action: UUID
    owner: UUID
    cited: bool
    operation: str
    observed_at: str
    read: Read | None
    outputs: list[Output]


class HandoffPage(Result):
    producer: UUID
    objective: str | None
    state: str
    reason: str | None
    sources: list[Source]
    next_read: Read | None
    selection: dict


def read_call(operation, **parameters):
    return {"operation": operation, "parameters": parameters}


def inspect(caller, args):
    from overbae.services.platform_operations import (
        OPERATIONS as REGISTRY,
    )  # Registry includes this operation.

    producers = AgentTask.objects.filter(project=caller.project)
    if caller.task:
        tasks.require_active(caller.task)
        producers = producers.filter(objective_record_id=caller.task.objective_record_id)
        if caller.task.assignment_key is not None:
            producers = producers.filter(
                Q(assignment_key=caller.task.assignment_key)
                | Q(pk__in=plans.related_tasks(caller.task))
                | Q(pk__in=receipts.reachable_actions(caller.task).values("run__task_id"))
            )
    producer = producers.filter(pk=args.producer).first()
    if producer is None:
        raise InputValidationError(
            "This producer is unavailable. Use an authorized shared receipt or ask the lead for the missing input via report_missing_input. A sibling task ID alone does not grant access."
        )
    allowed = {name for name, op in REGISTRY.items() if op.allowed(caller)}
    cited = [ref[7:] for ref in producer.result.get("evidence", ()) if ref.startswith("action:")]
    # A relay cannot transfer ownership or extend the objective's receipt scope.
    actions = (
        AgentAction.objects.filter(
            Q(
                run__task=producer,
                operation__in=[op.name for op in REGISTRY.values() if op.outputs],
            )
            | Q(pk__in=cited, run__task__objective_record_id=producer.objective_record_id),
            run__task__project=caller.project,
            state="succeeded",
        )
        .select_related("run__task")
        .order_by("created_at", "pk")
    )
    if caller.task:
        actions = actions.filter(pk__in=receipts.reachable_actions(caller.task))
    end = args.offset + args.limit
    action_page = list(actions[args.offset : end + 1])
    sources = []
    for action in action_page[: args.limit]:
        op = REGISTRY.get(action.operation)
        if not op:
            continue
        if caller.task:
            try:
                receipts.reachable(caller.task, action.pk)
            except InputValidationError:
                continue
        if op.effect == "read" and caller.task:
            try:
                receipts.evidence_source(caller.task, action, allow_outputs=True)
            except InputValidationError:
                continue
        visible, readers = records.shared_action_outputs_with_readers(caller, op, action)
        # Single-record reads can identify the subject of a finding without creating an artifact.
        if op.name == "read_project_records" and op.name in allowed:
            reopened = records.reopen(caller, action.result, limit=2)["records"]
            if len(reopened) == 1 and action.result.get("total") == 1:
                visible["observation"] = [reopened[0]["reference"]]
        job = action.result.get("job") if op.name == "train_model" else None
        outputs = []
        for kind, refs in visible.items():
            for ref in refs:
                resource = records.resource_reference(caller, ref, job=job)
                if ref.startswith(("graph_interpretation:", "action:")):
                    outputs.append(
                        {
                            "kind": kind,
                            "reference": ref,
                            "resource": ref,
                            "reads": [
                                read_call(
                                    "inspect_receipt", action=str(action.pk), output_reference=ref
                                )
                            ]
                            if "inspect_receipt" in allowed
                            else [],
                        }
                    )
                    continue
                reads = []
                binding = {}
                if op.output_reader in allowed:
                    binding = REGISTRY[op.output_reader].bind_source(caller, resource)
                    reads.append(binding["readback"])
                if "read_project_records" in allowed:
                    reads.append(read_call("read_project_records", reference=resource))
                if "traverse_platform_graph" in allowed:
                    reads.append(read_call("traverse_platform_graph", reference=resource))
                if "inspect_graph_memory" in allowed:
                    reads.append(
                        read_call(
                            "inspect_graph_memory", reference=resource, view="interpretations"
                        )
                    )
                outputs.append(
                    {
                        "kind": kind,
                        "reference": ref,
                        "resource": resource,
                        "reads": reads,
                        **(
                            {"file": {**binding["file"], "sha256": binding["fingerprint"]}}
                            if binding.get("file")
                            else {}
                        ),
                        **({"required_readers": readers} if kind == "artifact" else {}),
                    }
                )
        handle = None
        if "inspect_receipt" in allowed and (
            caller.task is None or op.name in allowed or op.outputs and visible
        ):
            handle = read_call("inspect_receipt", action=str(action.pk))
        if handle or outputs:
            sources.append(
                {
                    "action": action.pk,
                    "owner": action.run.task_id,
                    "cited": str(action.pk) in cited,
                    "operation": op.name,
                    "observed_at": action.created_at.isoformat(),
                    "read": handle,
                    "outputs": outputs,
                }
            )
    selection = args.model_dump(mode="json")
    share_context = caller.task is None or receipts.shareable_result(producer, caller.task)
    return {
        "producer": producer.pk,
        "objective": producer.objective if share_context else None,
        "state": producer.state,
        "reason": producer.result.get("cancellation", {}).get("reason")
        or producer.result.get("reason"),
        "sources": sources,
        "selection": selection,
        "next_read": read_call("inspect_handoff", **{**selection, "offset": end})
        if len(action_page) > args.limit
        else None,
    }


def reopen(caller, result):
    try:
        current = HandoffPage.model_validate(
            inspect(caller, Handoff.model_validate(result["selection"]))
        ).model_dump(mode="json", exclude_unset=True)
    except InputValidationError:
        return {"unavailable": True}
    return current if receipts.confirms_observation(current, result) else {"unavailable": True}


OPERATIONS = (
    Operation(
        "inspect_handoff",
        "Open a specialist's retained outputs, including accepted work published before its task completes. For file handoffs include required_readers in the recipient's scope.",
        Handoff,
        inspect,
        HandoffPage,
        project_saved_read=reopen,
        remote_read=True,
        receipt_fields=("producer", "objective", "state", "reason", "next_read"),
        receipt_collection="sources",
    ),
)
