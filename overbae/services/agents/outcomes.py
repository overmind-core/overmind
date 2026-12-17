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

Deliverable = Literal["answer", "artifact", "proposal", "execution", "product_verdict"]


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


def gap(task, summary, identifiers):
    own_failures = {
        str(pk)
        for pk in AgentAction.objects.filter(
            run__task=task, pk__in=identifiers, state="failed"
        ).values_list("pk", flat=True)
    }
    sources, related_effects = [], []
    caller = Caller(task.project, task.event.created_at, task=task)
    for identifier in dict.fromkeys(identifiers):
        if str(identifier) in own_failures:
            continue
        action = receipts.accessible(task, identifier)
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
    if not evidence:
        raise InputValidationError(
            "Cite a successful source read that establishes the missing prerequisite"
        )
    related = {
        **(
            {"failed_actions": [f"action:{pk}" for pk in sorted(own_failures)]}
            if own_failures
            else {}
        ),
        **({"related_actions": outputs + related_effects} if outputs or related_effects else {}),
    }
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
    for action in AgentAction.objects.filter(
        run__task=producer, state="succeeded", operation__in=producers
    ).order_by("run__step"):
        refs = producers[action.operation].outputs(action.result)
        if not any(refs.values()):
            continue
        try:
            if producer.pk != consumer.pk:
                receipts.reachable(consumer, action.pk)
            receipts.evidence_source(consumer, action, allow_outputs=True)
        except InputValidationError:
            continue
        work.append({"operation": action.operation, "action": str(action.pk), "evidence": refs})
    if work and producer.pk != consumer.pk and not receipts.shareable_result(producer, consumer):
        # The child's narrative may contain restricted inputs. Each native output has its own access check.
        caller = Caller(consumer.project, consumer.event.created_at, task=consumer)
        if not visible_outputs_only:
            return []
        visible = []
        for item in work:
            evidence = records.visible_outputs(caller, item["evidence"])
            if evidence:
                visible.append({**item, "evidence": evidence})
        return visible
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
    reads, output_refs = cited_sources(task, evidence_actions, validation=validation)
    evidence = list(dict.fromkeys(reads + output_refs))
    outputs = {}
    required = task.grant.get("deliverable", "answer")
    required_sources = set(task.grant.get("required_operations", ()))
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
            "completion": "partial",
            "reason": "unmet_prerequisite",
            "unresolved": list(unresolved),
        }
    if required_sources:
        raise MissingEvidenceError(", ".join(sorted(required_sources)))
    if required in {"artifact", "execution", "product_verdict", "proposal"} and not outputs.get(
        "artifact" if required == "proposal" else required
    ):
        raise MissingEvidenceError(required)
    if plans.snapshot(task).obligations and validation is None:
        raise MissingEvidenceError("validated plan obligations")
    return "succeeded", {**result, "completion": "complete"}
