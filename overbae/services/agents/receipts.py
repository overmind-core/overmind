import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from uuid import UUID

from django.db.models import Exists, OuterRef, Q
from pydantic import ValidationError

from overbae.core.errors import InputValidationError
from overbae.models import AgentAction
from overbae.services import context_graph
from overbae.services.agents import findings, tasks

current_projection = ContextVar("receipt_projection", default=None)


@contextmanager
def stage(metrics, name):
    start = perf_counter()
    try:
        yield
    finally:
        key = name + "_ms"
        metrics[key] = metrics.get(key, 0) + (perf_counter() - start) * 1000


@contextmanager
def receipt_projection(*, metrics=None):
    # Multiple artifacts can share the same transitive inputs. Read each pin once per
    # projection. Never carry that observation across a decision or into a write.
    token = current_projection.set(
        {"metrics": metrics, "sources": set()} if metrics is not None else {}
    )
    try:
        yield
    finally:
        current_projection.reset(token)


def bound_outputs(task, identifier):
    return task.grant.get("bound_outputs", {}).get(str(identifier)) if task else None


def require_output(task, identifier, reference):
    allowed = bound_outputs(task, identifier)
    if allowed is not None and reference not in allowed:
        raise InputValidationError("This output is outside the assigned inputs")


def accessible(task, identifier, *, operation=None):
    tasks.require_active(task)
    return reachable(task, identifier, operation=operation)


def readable(caller, identifier):
    if caller.task:
        tasks.require_active(caller.task)
        action = (
            reachable_actions(caller.task, include_failed=True)
            .filter(pk=identifier, run__task__project=caller.project)
            .first()
        )
        if action is None:
            raise InputValidationError("This receipt is unavailable to the task")
        if action.state == "failed":
            require_diagnostic_access(caller.task, action)
        return action
    action = AgentAction.objects.filter(
        Q(state="succeeded") | Q(native_state__isnull=False),
        pk=identifier,
        run__task__project=caller.project,
    ).first()
    if action is None:
        raise InputValidationError("Receipt unavailable in this project")
    return action


def diagnostics(action):
    saved = action.result
    details = {
        key: saved[key]
        for key in (
            "state",
            "error",
            "error_type",
            "reason",
            "code",
            "field",
            "summary",
            "workshop",
            "workshop_state",
        )
        if key in saved
    }
    if action.operation == "execute_workspace":
        terminal = action.retained.get("workspace", {}).get("terminal_reply")
        execution = terminal or saved.get("execution")
        if not execution and action.native_state in {"prepared", "running", "submission_unknown"}:
            execution = saved.get("progress")
        if isinstance(execution, dict):
            details["execution"] = {
                key: value for key, value in execution.items() if key != "output"
            }
    return details


def require_file_access(task, artifact):
    reference = f"agent_artifact:{artifact.pk}"
    try:
        require_output(task, artifact.owner_action_id, reference)
        reachable(task, artifact.owner_action_id)
    except InputValidationError:
        # A file attachment grants only these bytes to one recipient, never the producing receipt.
        if (
            task.assignment_key is None
            or not task.objective_record.events.filter(
                kind="feedback_received",
                recipient_key=task.assignment_key,
                payload__input__recipient__revision=task.assignment_revision,
                payload__input__receiver_task=str(task.pk),
                payload__input__attachments__contains=[
                    {
                        "reference": reference,
                        "fingerprint": artifact.sha256,
                        "file": {"owner_action": str(artifact.owner_action_id)},
                    }
                ],
            ).exists()
        ):
            raise
        tasks.require_active(task)


def shared_receipts(task):
    from overbae.services.platform_operations import OPERATIONS  # Registry includes receipts.
    from overbae.services.platform_operations.contracts import Caller

    bound = Q(pk__in=task.grant.get("shared_reads", ()))
    if task.assignment_key is None:
        return bound
    addressed = task.objective_record.events.filter(
        kind="feedback_received",
        recipient_key=task.assignment_key,
        payload__input__recipient__revision=task.assignment_revision,
    ).values_list("payload__input__actions", flat=True)
    shared = {identifier for group in addressed for identifier in group or ()}
    if not shared:
        return bound
    caller = Caller(task.project, task.event.created_at, task=task)
    reads = [name for name, op in OPERATIONS.items() if op.effect == "read" and op.allowed(caller)]
    # A diagnostic link alone must never grant access to an execution's artifacts.
    return bound | Q(pk__in=shared, operation__in=reads)


def reachable_actions(task, *, include_failed=False):
    from overbae.services.agents import plans  # Plan admission uses receipt visibility.

    objective_scope = Q(run__task__objective_record_id=task.objective_record_id)
    if task.assignment_key is None:
        permitted = objective_scope
    else:
        current = plans.snapshot(task)
        assignment = plans.current_assignment(task, plan=current)
        children = plans.related_tasks(task)
        relayed = set()
        for references in children.filter(tasks.retained_handoffs()).values_list(
            "result__evidence", flat=True
        ):
            for reference in references or ():
                if isinstance(reference, str) and reference.startswith("action:"):
                    try:
                        relayed.add(UUID(reference[7:]))
                    except ValueError:
                        continue
        permitted = objective_scope & (
            Q(run__task__assignment_key=task.assignment_key)
            | Q(run__task__in=children)
            | Q(pk__in=assignment.scope.receipt_bindings)
            | shared_receipts(task)
            | (Q(pk__in=relayed) & Q(run__task__in=plans.related_tasks(task, descendants=True)))
        )
    return AgentAction.objects.filter(
        permitted,
        run__task__project_id=task.project_id,
        state__in=["succeeded", "failed"] if include_failed else ["succeeded"],
    )


def reachable(task, identifier, *, operation=None):
    action = reachable_actions(task).filter(pk=identifier)
    if operation:
        action = action.filter(operation=operation)
    action = action.first()
    if action is None:
        raise InputValidationError("This receipt is unavailable to the task")
    return action


def diagnostic_action(task, identifier):
    tasks.require_active(task)
    action = (
        reachable_actions(task, include_failed=True)
        .select_related("run__task")
        .filter(pk=identifier)
        .first()
    )
    if action is None:
        raise InputValidationError("The diagnostic action is unavailable to the task")
    require_diagnostic_access(task, action)
    return action


def require_diagnostic_access(task, action):
    from overbae.services import platform_operations  # Registry includes receipt readers.
    from overbae.services.platform_operations.contracts import Caller

    operation = platform_operations.OPERATIONS.get(action.operation)
    if operation and not operation.allowed(Caller(task.project, task.event.created_at, task=task)):
        raise InputValidationError("The diagnostic operation is outside the current scope")


def confirms_observation(current, observed):
    """A projection may gain named metadata while every previously observed fact still holds."""
    if isinstance(observed, dict):
        return isinstance(current, dict) and all(
            key in current and confirms_observation(current[key], value)
            for key, value in observed.items()
        )
    if isinstance(observed, list):
        return (
            isinstance(current, list)
            and len(current) == len(observed)
            and all(
                confirms_observation(item, saved)
                for item, saved in zip(current, observed, strict=True)
            )
        )
    return type(current) is type(observed) and current == observed


def evidence_source(task, action, *, allow_outputs=False):
    if action.run.task_id != task.pk:
        action = reachable(task, action.pk)
    return _evidence_source(task, action, allow_outputs=allow_outputs)


def _evidence_source(task, action, *, allow_outputs):
    from overbae.services.platform_operations import (
        OPERATIONS,
    )  # Registry includes receipt readers.
    from overbae.services.platform_operations.contracts import Caller

    caller = Caller(task.project, task.event.created_at, task=task)
    seen = set()
    while True:
        operation = OPERATIONS.get(action.operation)
        if operation and operation.effect != "read" and allow_outputs:
            from overbae.services.platform_operations import records  # Registry includes receipts.

            kind = action.run.task.grant.get("deliverable")
            if kind in {"proposal", "launch"} and operation.start_action:
                if task.pk != action.run.task_id:
                    findings.require_read_scope(caller, action)
                checked = findings.check_operation(
                    caller,
                    operation,
                    action,
                    findings.OutputSelection(
                        validator=findings.DEFAULT_VALIDATORS[kind], validity="pinned_snapshot"
                    ),
                )
                if checked.status == "accepted":
                    return action
            if records.checked_action_outputs(caller, operation, action):
                return action
        if (
            not operation
            or not operation.source_evidence
            or operation.audience == "catalogue"
            or operation.effect != "read"
            or not operation.allowed(caller)
        ):
            raise InputValidationError(
                "Cite an authorized originating operation with retained evidence"
            )
        if action.operation != "inspect_receipt":
            if operation.project_saved_read and not confirms_observation(
                operation.reopen(caller, action.result), action.result
            ):
                raise InputValidationError(
                    "The source has changed or is unavailable. Read the current source before citing it"
                )
            return action
        if allow_outputs and action.retained.get("output_inspection"):
            from overbae.services.platform_operations import (
                resources,
            )  # Receipt inspection imports evidence resolution.

            resources.receipt_details(caller, resources.Receipt(action=str(action.pk)), action)
            return action
        if action.pk in seen or not action.result.get("id"):
            raise InputValidationError("The originating source read is unavailable")
        seen.add(action.pk)
        action = reachable(task, action.result["id"])


def authorized_read(task, identifier):
    return evidence_source(task, accessible(task, identifier))


def shareable_result(producer, consumer):
    snapshot = current_projection.get()
    if snapshot is None:
        return _shareable_result(producer, consumer)
    key = (
        producer.pk,
        consumer.pk,
        consumer.version,
        context_graph.fingerprint([producer.result, consumer.grant]),
    )
    if key not in snapshot:
        snapshot[key] = _shareable_result(producer, consumer)
    return snapshot[key]


def _shareable_result(producer, consumer):
    from overbae.services.platform_operations import (
        OPERATIONS,
    )  # Registry includes receipts.

    ids = {
        UUID(ref[7:]) for ref in producer.result.get("evidence", ()) if ref.startswith("action:")
    }
    sources = AgentAction.objects.filter(
        Q(run__task__objective_record_id=producer.objective_record_id),
        Q(pk__in=ids)
        | Q(
            run__task=producer,
            operation__in=[
                n
                for n, op in OPERATIONS.items()
                if op.effect == "read" and op.audience != "catalogue" and op.source_evidence
            ],
        ),
        run__task__project_id=consumer.project_id,
        state="succeeded",
    )
    permitted = reachable_actions(consumer).filter(pk=OuterRef("pk"))
    found = set()
    for source in sources.annotate(permitted=Exists(permitted)):
        if not source.permitted or bound_outputs(consumer, source.pk) is not None:
            return False
        found.add(source.pk)
        op = OPERATIONS.get(source.operation)
        if not op:
            return False
        try:
            if source.pk not in ids and diagnostic_read(consumer, source):
                continue
            _evidence_source(consumer, source, allow_outputs=True)
        except InputValidationError:
            return False
    return ids.issubset(found)


def diagnostic_read(task, action):
    if (
        action.operation != "inspect_receipt"
        or action.retained.get("output_inspection")
        or not action.result.get("id")
    ):
        return False
    # A pending operation can fail after inspection. Recheck its current disposition.
    origin = (
        reachable_actions(task, include_failed=True)
        .filter(pk=action.result["id"])
        .filter(Q(state="failed") | Q(operation__in=["describe_operation", "search_tools"]))
        .first()
    )
    if origin is None:
        return False
    require_diagnostic_access(task, action)
    require_diagnostic_access(task, origin)
    return True


def check_feedback_action(task, identifier):
    from overbae.services.platform_operations import OPERATIONS  # Registry includes receipts.

    action = AgentAction.objects.filter(
        pk=identifier,
        run__task__objective_record_id=task.objective_record_id,
        run__task__project_id=task.project_id,
        state__in=["succeeded", "failed"],
    ).first()
    if not action:
        raise InputValidationError("The referenced action is unavailable")
    require_diagnostic_access(task, action)
    operation = OPERATIONS.get(action.operation)
    if (
        action.state == "succeeded"
        and operation
        and operation.effect == "read"
        and operation.source_evidence
        and operation.audience != "catalogue"
        and not diagnostic_read(task, action)
    ):
        evidence_source(task, action, allow_outputs=True)


def feedback_projection(task, event, *, visited=frozenset()):
    payload = event.payload["input"]
    if event.kind == "dependency_needed" and payload.get("reason"):
        # The scheduler wrote this sentence. Dropping it leaves the lead with "unavailable"
        # and a catalogue of reads, which is how a blocked assignment spends the model budget.
        return {key: payload[key] for key in ("assignment", "reason", "bindings") if key in payload}
    if event.kind not in {"feedback_received", "dependency_needed"}:
        return payload
    try:
        if event.pk in visited or len(visited) >= 32:
            raise InputValidationError("Feedback provenance contains a cycle")
        if event.kind == "dependency_needed" and payload.get("event"):
            original = (
                task.objective_record.events.select_related("task")
                .filter(pk=payload["event"])
                .first()
            )
            if original is None or feedback_projection(
                task, original, visited=visited | {event.pk}
            ).get("unavailable"):
                raise InputValidationError("The originating feedback is unavailable")
        for reference in payload.get("evidence", []):
            identifier = UUID(str(reference).removeprefix("action:"))
            evidence_source(task, reachable(task, identifier), allow_outputs=True)
        # Direct messages cite their own sources. A completion summarizes the whole episode.
        if event.kind == "feedback_received" and "actions" in payload:
            for identifier in payload["actions"]:
                check_feedback_action(task, identifier)
            return payload
        if shareable_result(event.task, task):
            return payload
    except (InputValidationError, ValueError):
        pass
    return {
        key: payload[key]
        for key in ("objective", "assignment", "producer_task", "outcome", "recipient", "event")
        if key in payload
    } | {"unavailable": True}


def shared_reads(task, identifiers, *, predecessors=()):
    from overbae.services.platform_operations import (
        OPERATIONS,  # Registry includes receipts.
        records,
    )
    from overbae.services.platform_operations.contracts import Caller

    predecessor_ids = {p.pk for p in predecessors}
    result = []
    for identifier in dict.fromkeys(identifiers):
        action = accessible(task, identifier)
        source = evidence_source(task, action, allow_outputs=True)
        operation = OPERATIONS[source.operation]
        if operation.effect != "read":
            outputs = operation.outputs(source.result) if operation.outputs else {}
            if any(outputs.values()) and source.run.task_id in predecessor_ids:
                continue
            caller = Caller(task.project, task.event.created_at, task=task)
            if not records.shared_action_outputs(caller, operation, source):
                raise InputValidationError("Only published, accessible outputs can be delegated")
        result.append(str(source.pk))
    return result


def shared_sources(caller, available):
    from overbae.services.platform_operations import resources  # Registry includes receipts.

    shared = AgentAction.objects.filter(
        shared_receipts(caller.task),
        run__task__objective_record_id=caller.task.objective_record_id,
        run__task__project=caller.project,
        state="succeeded",
    ).order_by("created_at")
    result = []
    for action in shared:
        entry = {"action": str(action.pk), "operation": action.operation}
        if action.operation in available:
            result.append(entry)
        elif "inspect_receipt" in available:
            try:
                projection = resources.receipt_details(
                    caller, resources.Receipt(action=str(action.pk)), action
                )
            except InputValidationError:
                continue
            if "outputs" in projection:
                result.append(
                    {
                        **entry,
                        **{k: projection[k] for k in ("outputs", "partitions") if k in projection},
                    }
                )
    return result


def current_finding(task, result):
    if not task.grant.get("result_kind") or not result.get("source_action"):
        return result
    finding = findings.read(task, task, result["source_action"])
    return {
        **result,
        "finding": finding,
        **({} if finding else {"summary": "Finding unavailable."}),
    }


def display_cells(task, actions):
    from overbae.services.platform_operations import records  # Registry includes receipts.
    from overbae.services.platform_operations.contracts import Caller

    identifiers = set()
    produced = set()
    training = set()
    for action in actions:
        result = action["result"]
        plan = result.get("plan") or {}
        operation = action["operation"]
        if operation in {"query_dataset_version", "prepare_dataset"}:
            identifiers.add(result.get("cell"))
            identifiers.add(plan.get("source"))
            if operation == "prepare_dataset":
                produced.add(result.get("cell"))
        elif operation == "partition_dataset":
            identifiers.add(plan.get("source_cell"))
            produced.update(member["cell"] for member in result.get("members", []))
        elif operation == "evaluate":
            identifiers.add(plan.get("request", {}).get("cell"))
        elif operation == "train_model":
            training.add(plan.get("cell"))
        elif operation == "repair_evaluation_cells":
            identifiers.add(plan.get("cell"))
        elif operation == "execute_workspace":
            for item in plan.get("inputs", []):
                ref = item.get("reference", "")
                if ref.startswith("cell:"):
                    identifiers.add(ref[5:])
        elif operation == "assemble_dataset":
            for publication in result.get("publications") or [result.get("published")]:
                if publication:
                    produced.add(publication["prepared"]["cell"])
                    produced.update(item["cell"] for item in publication["outputs"])
    identifiers.update(produced, training)
    identifiers.discard(None)
    if not identifiers:
        return []
    caller = Caller(task.project, task.event.created_at, task=task)
    cells = records.visible(caller, "cell", identifiers=identifiers)
    return [
        {
            "cell": str(pk),
            "dataset": str(dataset),
            "dataset_name": name,
            "title": title,
            "produced": str(pk) in produced,
            "training_input": str(pk) in training,
        }
        for pk, dataset, name, title in cells.order_by("dataset_id", "position").values_list(
            "pk", "dataset_id", "dataset__name", "title"
        )
    ]


def task_result(action, task):
    result = display(action, task)
    if result.get("unavailable"):
        return result
    native = native_execution(action)
    if native and action.operation == "execute_workspace" and action.native_state == "running":
        workspace = action.retained.get("workspace", {})
        if action.result.get("state") == "cleanup_pending":
            native["stage"] = "cleanup"
        elif workspace.get("terminal_reply"):
            native["stage"] = "collecting"
        elif workspace.get("staged"):
            native["stage"] = (
                "executing"
                if action.result.get("progress", {}).get("state") == "running"
                else "submitting"
            )
        elif workspace.get("runtime"):
            native["stage"] = "staging"
        elif workspace.get("sandbox"):
            native["stage"] = "checking_runtime"
        elif workspace.get("creation_started"):
            native["stage"] = "provisioning"
        elif workspace:
            native["stage"] = "preparing"
    if native:
        result = {**result, "native_execution": native}
    if action.operation != "execute_workspace":
        return result
    code = action.arguments.get("validated_parameters", {}).get("code")
    if isinstance(code, str) and hashlib.sha256(code.encode()).hexdigest() == result.get(
        "plan", {}
    ).get("code_sha256"):
        return {**result, "source_code": code}
    return result


def display(action, task, *, history=False):
    from overbae.services.platform_operations import (
        OPERATIONS,
        records,
        resources,
    )  # Registry includes receipts.
    from overbae.services.platform_operations.contracts import Caller

    caller = Caller(task.project, task.event.created_at, task=task)
    operation = OPERATIONS.get(action.operation)
    if action.state == "succeeded" and operation and action.run.task_id != task.pk:
        try:
            action = reachable(task, action.pk)
            outputs = resources.shared_receipt_outputs(caller, action)
            if outputs is not None:
                return {"outputs": outputs}
        except InputValidationError:
            return {"unavailable": True}
    if action.state == "succeeded" and operation and not operation.allowed(caller, reopening=True):
        return {"unavailable": True}
    if action.state == "succeeded" and operation and operation.project_saved_read:
        if (
            history
            and action.operation == "read_project_records"
            and action.result.get("kind") is None
            and action.result.get("selection")
        ):
            return records.reopen(caller, action.result, history=True)
        return operation.reopen(caller, action.result)
    if action.operation == "inspect_receipt" and action.state == "succeeded":
        try:
            args = resources.Receipt.model_validate(
                action.arguments.get("validated_parameters", action.arguments.get("parameters", {}))
            )
            if action.retained.get("output_inspection"):
                return resources.receipt_details(
                    caller,
                    args.model_copy(update={"action": action.pk, "output_reference": None}),
                    action,
                )
            origin = readable(caller, args.action)
            return resources.receipt_details(caller, args, origin)
        except (InputValidationError, ValidationError):
            return {"unavailable": True}
    if action.operation == "describe_operation" and action.state == "succeeded":
        from overbae.services.platform_operations import describe  # Registry includes receipts.

        try:
            return describe(
                action.arguments.get("text", ""),
                Caller(task.project, task.event.created_at, task=task),
            )
        except InputValidationError:
            return {"unavailable": True}
    if action.state == "succeeded" and action.operation == "search_tools":
        from overbae.services.platform_operations import (
            catalogue,
        )

        query = catalogue.CatalogQuery.model_validate(
            action.arguments.get("validated_parameters", action.arguments.get("parameters", {}))
        )
        try:
            return catalogue.search(caller, query)
        except InputValidationError:
            return {"unavailable": True}
    contract = findings.BY_OPERATION.get(action.operation)
    if action.state == "succeeded" and contract and contract.restricts_summary(action):
        return {contract.receipt_field: contract.inspect(action, task)}
    if action.operation == "finish":
        return current_finding(task, action.result)
    native = native_execution(action)
    return {**action.result, **({"native_execution": native} if native else {})}


def native_execution(action):
    if action.native_state is None:
        return None
    observation = action.retained.get("native_observation", {})
    migration = action.retained.get("native_migration", {})
    return {
        "state": action.native_state,
        "canonical_action": str(action.native_owner_id or action.pk),
        "references": action.retained.get("native_permit", {}).get("references", []),
        "deadline": action.native_deadline.isoformat() if action.native_deadline else None,
        "next_attempt_at": action.native_next_attempt_at.isoformat()
        if action.native_next_attempt_at
        else None,
        **{
            key: observation[key]
            for key in (
                "submission_acknowledged",
                "cancellation_acknowledged",
                "attachment",
                "last_error",
                "failures",
            )
            if key in observation
        },
        **(
            {
                "authority_unavailable": True,
                "reasons": migration.get("reasons", []),
                "changed_fields": migration.get("changed_fields", []),
            }
            if migration.get("disposition") == "unavailable"
            else {}
        ),
    }
