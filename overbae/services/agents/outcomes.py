from typing import Literal

from django.core.exceptions import ObjectDoesNotExist

from overbae.core.errors import InputValidationError
from overbae.models import AgentAction
from overbae.services import platform_operations
from overbae.services.agents import (
    findings,
    plans,
    receipts,
)
from overbae.services.platform_operations import records, resources
from overbae.services.platform_operations.contracts import Caller

Deliverable = Literal["answer", "artifact", "proposal", "launch", "execution", "product_verdict"]


class MissingEvidenceError(InputValidationError):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(f"Completion requires retained {kind} evidence")


def accepted_origins(validation):
    return {
        (
            item["request"]["obligation_key"],
            item["request"]["obligation_revision"],
            tuple(item["request"]["actions"]),
            tuple(item["result"]["outputs"]),
        )
        for item in (validation or {}).get("acceptances", [])
        if item["result"]["status"] == "accepted"
    }


def cited_sources(task, identifiers, *, validation=None):
    reads, outputs = [], []
    for index, identifier in enumerate(identifiers):
        source = receipts.accessible(task, identifier)
        if source.operation == "validate_outputs":
            # Closeout already includes these freshly checked origins. A validation is never evidence itself.
            cited = accepted_origins(source.result)
            if cited and cited <= accepted_origins(validation):
                continue
        try:
            origin = receipts.evidence_source(task, source, allow_outputs=True)
        except InputValidationError as error:
            raise InputValidationError(
                f"evidence_actions[{index}] ({source.operation} {identifier}): {error.detail}. "
                "Cite the source directly. Omit coordination receipts; accepted origins are included automatically."
            ) from error
        refs = (
            reads if platform_operations.OPERATIONS[origin.operation].effect == "read" else outputs
        )
        ref = f"action:{origin.pk}"
        if ref not in refs:
            refs.append(ref)
    return reads, outputs


def partial_sources(task, identifiers):
    failures = set()
    sources, related_effects = [], []
    caller = Caller(task.project, task.event.created_at, task=task)
    for identifier in dict.fromkeys(identifiers):
        action = receipts.diagnostic_action(task, identifier)
        if action.state == "failed":
            failures.add(str(action.pk))
            continue
        if action.result.get("state") == "not_authorized":
            related_effects.append(f"action:{action.pk}")
            continue
        operation = platform_operations.OPERATIONS.get(action.operation)
        if operation and operation.execution == "async" and action.native_state != "succeeded":
            resources.receipt_details(caller, resources.Receipt(action=action.pk), action)
            try:
                findings.native_evidence(action)
            except ObjectDoesNotExist as error:
                raise InputValidationError("The related execution is unavailable") from error
            related_effects.append(f"action:{action.pk}")
        else:
            sources.append(identifier)
    evidence, outputs = cited_sources(task, sources)
    related = {
        **({"failed_actions": [f"action:{pk}" for pk in sorted(failures)]} if failures else {}),
        **({"related_actions": outputs + related_effects} if outputs or related_effects else {}),
    }
    return evidence, related


def gap(task, summary, identifiers):
    evidence, related = partial_sources(task, identifiers)
    if not evidence:
        raise InputValidationError(
            "Cite a successful source read that establishes the missing prerequisite"
        )
    return "failed", {
        "reason": "unmet_prerequisite",
        "completion": "partial",
        "summary": summary,
        "evidence": evidence,
        **related,
        "deliverable": task.grant.get("deliverable", "answer"),
        "outputs": {},
    }


def completed_work(producer, consumer, *, visible_outputs_only=False):
    if producer.project_id != consumer.project_id:
        return []
    producers = {name: op for name, op in platform_operations.OPERATIONS.items() if op.outputs}
    work = []
    caller = Caller(consumer.project, consumer.event.created_at, task=consumer)
    for action in (
        AgentAction.objects.filter(run__task=producer, state="succeeded", operation__in=producers)
        .select_related("run__task")
        .order_by("run__step")
    ):
        refs = producers[action.operation].outputs(action.result)
        if not any(refs.values()):
            continue
        try:
            if producer.pk != consumer.pk:
                receipts.reachable(consumer, action.pk)
            receipts.evidence_source(consumer, action, allow_outputs=True)
        except InputValidationError:
            continue
        item = {"operation": action.operation, "action": str(action.pk)}
        if producer.pk != consumer.pk:
            refs, readers = records.shared_action_outputs_with_readers(
                caller, producers[action.operation], action
            )
            if not any(refs.values()):
                continue
            if readers:
                item["required_readers"] = sorted(readers)
            if action.operation in {"prepare_dataset", "partition_dataset"}:
                outputs = action.result.get("members") or [action.result]
                item["versions"] = [
                    {key: row[key] for key in ("cell", "role", "rows", "fingerprint") if key in row}
                    for row in outputs
                    if f"cell:{row.get('cell')}" in refs.get("artifact", ())
                ]
        work.append({**item, "evidence": refs})
    if (
        work
        and producer.pk != consumer.pk
        and not visible_outputs_only
        and not receipts.shareable_result(producer, consumer)
    ):
        return []
    return work


def retain_completed_work(task, result):
    work = completed_work(task, task)
    for child in (
        plans.related_tasks(task, descendants=True)
        .exclude(pk=task.pk)
        .select_related("project", "event")
        .order_by("created_at")
    ):
        work.extend(completed_work(child, task, visible_outputs_only=True))
    if not work:
        return result
    outputs = {kind: list(refs) for kind, refs in result.get("outputs", {}).items()}
    for item in work:
        for kind, refs in item["evidence"].items():
            outputs[kind] = list(dict.fromkeys([*outputs.get(kind, []), *refs]))
    return {
        **result,
        "outputs": outputs,
        "evidence": list(
            dict.fromkeys(
                [*result.get("evidence", []), *(f"action:{item['action']}" for item in work)]
            )
        ),
    }


def direct_output(task, kind, evidence, *, artifacts=()):
    caller = Caller(task.project, task.event.created_at, task=task)
    candidates = AgentAction.objects.filter(
        run__task=task, state="succeeded", arguments__has_key="validated_parameters"
    ).select_related("run__task__project", "run__task__event")
    if kind == "proposal":
        candidates = candidates.filter(retained__has_key="proposal_stamp")
    elif kind == "launch":
        candidates = candidates.filter(native_state__in=["running", "succeeded"])
    else:
        candidates = candidates.filter(
            operation__in=[
                name
                for name, op in platform_operations.OPERATIONS.items()
                if kind in op.output_kinds
            ]
        )
    origins = []
    for action in candidates:
        operation = platform_operations.OPERATIONS.get(action.operation)
        if (
            not operation
            or findings.DEFAULT_VALIDATORS[kind] not in operation.acceptance_validators
        ):
            continue
        if kind == "artifact" and (
            action.result.get("state") in {"not_authorized", "proposed"}
            or not operation.outputs
            or not operation.outputs(action.result).get(kind)
        ):
            continue
        if artifacts and (
            not operation.proposal_source
            or operation.proposal_source(action.result["plan"]) not in artifacts
        ):
            continue
        origins.append((action, operation))
    selected = [pair for pair in origins if f"action:{pair[0].pk}" in evidence]
    if kind == "proposal" and not artifacts and not selected:
        # A formal proposal takes precedence over exploratory estimates.
        selected = [pair for pair in origins if pair[1].start_action]
    if len(selected or origins) != 1:
        if artifacts and origins:
            raise InputValidationError("Select one matching plan in evidence_actions")
        return []
    origin, operation = (selected or origins)[0]
    if (
        not operation.allowed(caller)
        or origin.retained.get("native_migration", {}).get("disposition") == "unavailable"
        or (kind == "artifact" and operation.missing_output_readers(caller, origin))
    ):
        return []
    checked = findings.check_operation(
        caller,
        operation,
        origin,
        findings.OutputSelection(
            validator=findings.DEFAULT_VALIDATORS[kind], validity="revalidate"
        ),
    )
    if checked.status != "accepted":
        if artifacts:
            raise MissingEvidenceError("proposal")
        return []
    ref = f"action:{origin.pk}"
    if ref not in evidence:
        evidence.append(ref)
    return checked.outputs


def finish(
    task,
    summary,
    *,
    source_action=None,
    evidence_actions=(),
    unresolved=(),
    limitations=(),
    validation=None,
):
    diagnostics = {}
    if unresolved:
        evidence, diagnostics = partial_sources(task, evidence_actions)
    else:
        reads, output_refs = cited_sources(task, evidence_actions, validation=validation)
        evidence = list(dict.fromkeys(reads + output_refs))
    outputs = {}
    required = task.grant.get("deliverable", "answer")
    required_sources = set(task.grant.get("required_operations", ()))
    draft_accepted = False
    accepted = []
    for item in (validation or {}).get("acceptances", []):
        if item["result"]["status"] != "accepted":
            continue
        request = item["request"]
        obligation = next(
            entry
            for entry in plans.snapshot(task).obligations
            if entry.key == request["obligation_key"]
        )
        outputs.setdefault(obligation.output_kind, []).extend(item["result"]["outputs"])
        if required == "execution" and obligation.required and item["result"].get("executions"):
            outputs.setdefault("execution", []).extend(item["result"]["executions"])
        evidence.extend(f"action:{identifier}" for identifier in request["actions"])
        if obligation.operation:
            required_sources.discard(obligation.operation)
        if obligation.operation == "propose_evaluation" and obligation.output_kind == "artifact":
            draft_accepted = True
        accepted.append(item["event"])
    result = {
        "summary": summary,
        "evidence": list(dict.fromkeys(evidence)),
        "deliverable": required,
        "outputs": {kind: list(dict.fromkeys(refs)) for kind, refs in outputs.items()},
        "acceptances": accepted,
        **({"limitations": list(limitations)} if limitations else {}),
    }
    if kind := task.grant.get("result_kind"):
        finding = findings.read(task, task, source_action)
        if finding is None and not unresolved:
            raise MissingEvidenceError(kind)
        if finding:
            result.update(source_action=str(source_action), finding=finding)
    if unresolved:
        return "failed", {
            **result,
            **diagnostics,
            "completion": "partial",
            "reason": "unmet_prerequisite",
            "unresolved": list(unresolved),
        }
    if required_sources:
        raise MissingEvidenceError(", ".join(sorted(required_sources)))
    if (
        required in {"artifact", "proposal", "launch"}
        and not outputs.get(required)
        and not plans.snapshot(task).obligations
        and (refs := direct_output(task, required, result["evidence"]))
    ):
        outputs[required] = result["outputs"][required] = refs
    if (
        required == "artifact"
        and outputs.get("artifact")
        and not outputs.get("proposal")
        and (
            refs := direct_output(
                task, "proposal", result["evidence"], artifacts=outputs["artifact"]
            )
        )
    ):
        result["outputs"]["proposal"] = refs
    if required == "launch":
        outstanding = AgentAction.objects.filter(
            run__task=task, native_state="running", native_owner_id__isnull=True
        )
        if any(
            f"action:{identifier}" not in result["evidence"]
            for identifier in outstanding.values_list("pk", flat=True)
        ):
            raise MissingEvidenceError("launch receipts for all active jobs")
    if required == "proposal" and not outputs.get("proposal") and not draft_accepted:
        raise MissingEvidenceError(required)
    if required in {"artifact", "execution", "product_verdict", "launch"} and not outputs.get(
        required
    ):
        raise MissingEvidenceError(required)
    if plans.snapshot(task).obligations and validation is None:
        raise MissingEvidenceError("validated plan obligations")
    return "succeeded", {**result, "completion": "complete"}
