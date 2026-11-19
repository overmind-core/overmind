from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from jsonschema import Draft202012Validator

from overbae.core.errors import InputValidationError
from overbae.models import (
    ResearchAction,
    ResearchAgent,
    ResearchAssignment,
    ResearchEvent,
)
from overbae.services import context_graph, research_evidence, research_requests, research_services
from overbae.services.research_contract import TOOLS

ROLES = {
    "lead": "Own the research objective, experiment selection, shared execution limits and integration. Delegate only distinct questions that benefit from specialist work or independent scrutiny. Accept exact handoffs after checking their evidence. Admit all shared mutations and paid runs. Replan from observations; no fixed specialist sequence is required.",
    "data": "Investigate task semantics, source provenance, label quality, prediction-time inputs, leakage and transformations. Return executable transformations, data contracts and measured audits. Preserve source identities. Never infer that a target is available at prediction time.",
    "training": "Investigate model and recipe suitability, author executable training code and analyze trajectories and checkpoints. Propose observation-driven experiments with a baseline, expected effect, disconfirming evidence and verification plan. Recommend continuing healthy runs when justified. The lead executes shared changes.",
    "evaluation": "Independently investigate development behavior, benchmark validity, error slices, regressions and task acceptance. Distinguish operational success from useful output and uncertain measurements from verified improvements. Do not use sealed final labels for iteration. Return reproducible evaluators and evidence-backed recommendations.",
    "runtime": "Investigate execution constraints, pinned dependencies, hardware and memory, serialization, checkpoints, serving contracts and failures. Distinguish rejected work from pending or unknown provider outcomes. Return reproducible diagnoses and repairs for the lead to execute; never resubmit an unknown external action.",
    "research": "Investigate the assigned cross-domain scientific question. Separate observations, alternative explanations and falsifiable hypotheses. Return reproducible evidence and limitations to the lead; do not take over its orchestration or shared mutations.",
}
LEAD_TOOLS = {
    "ask_user",
    "delegate",
    "manage_agent",
    "review_handoff",
    "retain_pipeline",
    "workshop",
    "serving",
}
HELPER_CONSTRAINTS = {
    "asset": {"properties": {"operation": {"enum": ["list", "inspect"]}}},
    "prediction": {"properties": {"operation": {"const": "inspect"}}},
    "score": {"properties": {"operation": {"const": "inspect"}}},
    "component": {"not": {}},
    "platform": {
        "anyOf": [
            {"properties": {"name": {"enum": sorted(research_services.READS)}}},
            {"required": ["describe"], "properties": {"describe": {"const": True}}},
        ]
    },
    "experiment": {"properties": {"operation": {"const": "inspect"}}},
    "benchmark": {"properties": {"operation": {"enum": ["catalog", "inspect"]}}},
    "training": {
        "anyOf": [
            {"properties": {"operation": {"enum": ["inspect", "runtime"]}}},
            {"required": ["describe"], "properties": {"describe": {"const": True}}},
        ]
    },
}


def role(agent):
    return "lead" if agent.parent_id is None else agent.role


def permits(agent, tool, arguments=None):
    if agent.parent_id is None:
        return True
    if tool in LEAD_TOOLS:
        return False
    if tool in HELPER_CONSTRAINTS and arguments is not None:
        return Draft202012Validator(HELPER_CONSTRAINTS[tool]).is_valid(arguments)
    return True


def references(assignment, items):
    result = []
    for item in items:
        if item.kind == "action":
            receipt = ResearchAction.objects.filter(
                pk=item.id, agent__assignment=assignment
            ).first()
            if receipt is None:
                raise InputValidationError("Evidence actions must belong to this assignment")
            if receipt.state not in {"completed", "failed", "denied", "unknown"} or (
                receipt.tool == "workspace"
                and receipt.result.get("state") in {"accepted", "running"}
            ):
                raise InputValidationError(
                    "Inspect or finish pending execution before citing it in a handoff"
                )
            result.append(
                {
                    "kind": "action",
                    "id": str(receipt.pk),
                    "state": receipt.state,
                    "fingerprint": context_graph.fingerprint(receipt.result),
                }
            )
        else:
            artifact = research_evidence.artifacts(assignment).filter(pk=item.id).first()
            if artifact is None:
                raise InputValidationError("Evidence artifacts must be visible in this assignment")
            result.append({"kind": "artifact", "id": str(artifact.pk), "sha256": artifact.sha256})
    return result


def handoff_status(agent):
    handoff = agent.result.get("handoff")
    if not handoff:
        return {"state": "not_submitted"}
    review = agent.assignment.events.filter(kind="handoff_review", payload__handoff=handoff).first()
    return {
        "handoff": handoff,
        "state": "withdrawn"
        if agent.state == "cancelled"
        else review.payload["decision"]
        if review
        else "submitted",
        "review": review.payload if review else None,
    }


def dependencies(agent):
    result = []
    for identifier in agent.work_order.get("depends_on", []):
        bound = agent.work_order.get("handoffs", {}).get(identifier)
        if bound:
            result.append({"agent": identifier, **bound})
            continue
        predecessor = agent.assignment.agents.get(pk=identifier)
        status = handoff_status(predecessor)
        result.append(
            {
                "agent": str(predecessor.pk),
                **status,
                "artifacts": predecessor.result.get("artifacts", [])
                if status["state"] == "accepted"
                else [],
            }
        )
    return result


def bind_dependencies(agent):
    bindings = dict(agent.work_order.get("handoffs", {}))
    for item in dependencies(agent):
        if item["state"] == "accepted" and item["agent"] not in bindings:
            bindings[item["agent"]] = {key: value for key, value in item.items() if key != "agent"}
    if bindings != agent.work_order.get("handoffs", {}):
        agent.work_order = {**agent.work_order, "handoffs": bindings}
        agent.save(update_fields=["work_order"])


def ready(agent):
    scope = research_requests.for_assignment(agent.assignment) if agent.parent_id else None
    if scope and scope["mode"] in {"pending", "edit"}:
        return False
    if not all(item["state"] == "accepted" for item in dependencies(agent)):
        return False
    if (
        agent.work_order.get("responsibility") == "independent-evaluation"
        and not agent.actions.exists()
    ):
        # The lead owns setup; independent review starts with evidence or an explicit request.
        return (
            agent.assignment.artifacts.exists()
            or agent.assignment.events.filter(
                kind="agent_message", payload__recipient=str(agent.pk)
            ).exists()
            or research_evidence.campaigns(agent.assignment, observe=True)
            .filter(trials__job__validation_runs__state="completed")
            .exists()
            or research_evidence.campaigns(agent.assignment, observe=True)
            .filter(trials__job__status="failed")
            .exists()
        )
    return True


def resume_blocker(agent):
    # Research owns resource accounting and imports team lifecycle operations.
    from overbae.services import research

    if agent.assignment.state != "running":
        return "This assignment no longer has execution authority"
    status = handoff_status(agent)["state"]
    if status == "submitted":
        return "Review the current handoff before resuming its author"
    if agent.actions.filter(state="running", tool__in=TOOLS).exists():
        return "Settle the helper's in-flight actions before resuming"
    if agent.role != "evaluation" and status in {"accepted", "rejected"}:
        return "Reviewed handoffs are immutable; delegate a new task for follow-up"
    if agent.state not in {"blocked", "unmet", "cancelled", "exhausted"} and not (
        agent.role == "evaluation" and agent.state == "completed"
    ):
        return "Only stopped helpers may resume"
    allowance = research.allowance(agent.assignment, agent)
    if (
        allowance["remaining_seconds"] < 60
        or research.model_calls(agent.assignment)
        >= agent.assignment.specification["budget"]["max_model_calls"]
    ):
        return "The helper's original resources are exhausted"
    return None


def coordination(agent):
    if agent.assignment.state != "running":
        return {"message": False, "next_tool": None}
    active = agent.state in {"ready", "running", "waiting"}
    handoff = handoff_status(agent)
    if active:
        return {"message": True, "next_tool": "message_agent"}
    if handoff["state"] == "submitted":
        return {"message": False, "next_tool": "review_handoff", "handoff": handoff["handoff"]}
    if agent.parent_id:
        blocker = resume_blocker(agent)
        if blocker is None:
            return {"message": False, "next_tool": "manage_agent", "operation": "resume"}
        return {
            "message": False,
            "next_tool": "delegate" if agent.role != "evaluation" else None,
            "resume_blocked": blocker,
        }
    return {"message": False, "next_tool": None}


def record(agent):
    return {
        "id": str(agent.pk),
        "parent": str(agent.parent_id) if agent.parent_id else None,
        "role": role(agent),
        "task": agent.task,
        "state": agent.state,
        "work_order": agent.work_order,
        "handoff": handoff_status(agent),
        "dependencies": dependencies(agent),
        "coordination": coordination(agent),
    }


def inbox(agent, *, after=0, limit=20):
    rows = list(
        agent.assignment.events.filter(
            kind="agent_message",
            payload__recipient=str(agent.pk),
            pk__gt=max(after, agent.inbox_after),
        ).order_by("pk")[: limit + 1]
    )
    page = rows[:limit]
    return {
        "messages": [{"event": entry.pk, **entry.payload} for entry in page],
        "next_after": page[-1].pk if len(rows) > limit else None,
        "acknowledged_through": agent.inbox_after,
    }


@transaction.atomic
def acknowledge(agent, events):
    locked = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
    identifiers = sorted(set(events))
    if not identifiers:
        raise InputValidationError("Supply the message IDs you read")
    messages = locked.assignment.events.filter(
        kind="agent_message", payload__recipient=str(locked.pk)
    )
    if messages.filter(pk__in=identifiers).count() != len(identifiers):
        raise InputValidationError("Acknowledge only your own inbox messages")
    new = [identifier for identifier in identifiers if identifier > locked.inbox_after]
    if new:
        pending = list(
            messages.filter(pk__gt=locked.inbox_after, pk__lte=new[-1])
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if pending != new:
            raise InputValidationError(
                "Read and acknowledge earlier messages before advancing the inbox"
            )
        locked.inbox_after = new[-1]
        locked.save(update_fields=["inbox_after"])
    return {"acknowledged_through": locked.inbox_after}


def prepare_handoff(action, request):
    agent = action.agent
    expected = {item["name"]: item for item in agent.work_order.get("deliverables", [])}
    supplied = {item.name: item for item in request.deliverables}
    if len(supplied) != len(request.deliverables) or set(supplied) - set(expected):
        raise InputValidationError("Return each declared deliverable once using its exact name")
    if request.outcome == "completed" and set(supplied) != set(expected):
        raise InputValidationError(
            "Complete each declared deliverable or report the task unmet/blocked"
        )
    resolved = []
    for name, value in supplied.items():
        artifacts = list(agent.assignment.artifacts.filter(pk__in=value.artifacts, agent=agent))
        if len(artifacts) != len(set(value.artifacts)) or set(value.artifacts) - set(
            request.artifacts
        ):
            raise InputValidationError(
                "deliverables.artifacts accepts only your own artifacts, also listed in artifacts. "
                "Put another agent's candidate in reviewed_artifacts. A finding deliverable can "
                "supply findings without creating a new artifact."
            )
        kind = expected[name]["kind"]
        if kind != "finding" and not any(item.kind == kind for item in artifacts):
            raise InputValidationError("Return an artifact of the declared deliverable kind")
        if kind == "finding" and not value.findings:
            raise InputValidationError("A finding deliverable requires structured findings")
        findings = [
            {
                **item.model_dump(mode="json"),
                "evidence": references(agent.assignment, item.evidence),
            }
            for item in value.findings
        ]
        resolved.append(
            {
                "name": name,
                "acceptance": expected[name]["acceptance"],
                "findings": findings,
                "artifacts": [
                    {"id": str(item.pk), "sha256": item.sha256, "kind": item.kind}
                    for item in artifacts
                ],
            }
        )
    if (request.reviewed_artifacts or request.reviewed_campaigns) and agent.role != "evaluation":
        raise InputValidationError(
            "Only evaluation specialists submit independent verification bindings"
        )
    reviewed = list(
        research_evidence.artifacts(agent.assignment)
        .filter(pk__in=request.reviewed_artifacts)
        .exclude(agent=agent)
        .select_related("action")
    )
    if len(reviewed) != len(set(request.reviewed_artifacts)) or any(
        item.metadata.get("access") == "final_data" for item in reviewed
    ):
        raise InputValidationError("Verify visible candidate artifacts authored by another agent")
    reviewable_states = {"completed"}
    if request.verification_verdict in {"failed", "insufficient"}:
        reviewable_states |= {"failed", "stopped", "exhausted"}
    campaigns = list(
        research_evidence.campaigns(agent.assignment, observe=True)
        .select_related("selected_trial__job", "evaluation")
        .filter(
            Q(state__in=reviewable_states)
            | Q(state="selected", final_cell__isnull=True, selected_trial__isnull=False),
            pk__in=request.reviewed_campaigns,
        )
    )
    if len(campaigns) != len(set(request.reviewed_campaigns)):
        raise InputValidationError(
            "Review this assignment's settled campaigns. A passed verdict requires completed "
            "qualification, or a selected development-only campaign without a final dataset."
        )
    if agent.role == "evaluation" and request.outcome == "completed":
        findings = [finding for item in resolved for finding in item["findings"]]
        if (
            request.verification_verdict is None
            or not (reviewed or campaigns)
            or not any(
                finding["kind"] == "observation" and finding["evidence"] for finding in findings
            )
        ):
            raise InputValidationError(
                "Verification needs verification_verdict, reviewed_artifacts or reviewed_campaigns, "
                "and evidence-backed observations in deliverables[].findings"
            )
        cited_artifacts = {
            reference["id"]
            for finding in findings
            for reference in finding["evidence"]
            if reference["kind"] == "artifact"
        }
        if any(str(item.pk) not in cited_artifacts for item in reviewed):
            raise InputValidationError(
                "Cite each exact reviewed candidate in the verification evidence"
            )
    native_checks = []
    if request.verification_verdict == "passed":
        # Acceptance reads team handoffs, so import after the team module is initialized.
        from overbae.services.research_acceptance import review_data

        for artifact in reviewed:
            if (
                artifact.kind == "data"
                and artifact.action.tool == "platform"
                and artifact.action.arguments.get("name") == "export_data"
            ):
                checked = review_data(agent.assignment, artifact)
                if not checked["accepted"]:
                    raise InputValidationError(
                        "The retained export does not match its exact source records"
                    )
                native_checks.append(checked)
    return {
        "handoff": str(action.pk),
        "deliverables": resolved,
        "verification": {
            "artifacts": [{"id": str(item.pk), "sha256": item.sha256} for item in reviewed],
            "campaigns": [campaign_binding(item) for item in campaigns],
            "verdict": request.verification_verdict,
            **({"native_checks": native_checks} if native_checks else {}),
        },
    }


def campaign_binding(campaign):
    job = campaign.selected_trial.job if campaign.selected_trial_id else None
    return {
        "id": str(campaign.pk),
        "selected_trial": str(campaign.selected_trial_id),
        "evaluation": str(campaign.evaluation_id),
        "state": campaign.state,
        "model_identity": job.result.get("artifact_identity") if job else None,
        "checkpoint_selection": job.result.get("checkpoint_selection") if job else None,
        "evaluation_fingerprint": context_graph.fingerprint(
            {"config": campaign.evaluation.config, "results": campaign.evaluation.results}
        )
        if campaign.evaluation_id
        else None,
    }


def accepted_verifications(assignment):
    reviews = list(
        assignment.events.filter(kind="handoff_review", payload__decision="accepted").order_by("pk")
    )
    handoffs = {
        str(action.pk): action
        for action in ResearchAction.objects.filter(
            pk__in=[review.payload["handoff"] for review in reviews],
            agent__assignment=assignment,
            agent__role="evaluation",
            tool="finish",
            state="completed",
        )
    }
    return [
        {
            "handoff": str(handoff.pk),
            "evaluator": str(handoff.agent_id),
            "review": review.payload,
            "outcome": handoff.result.get("outcome"),
            "summary": handoff.result.get("summary"),
            "verification": handoff.result.get("verification", {}),
            "deliverables": handoff.result.get("deliverables", []),
        }
        for review in reviews
        if (handoff := handoffs.get(review.payload["handoff"]))
    ]


def require_verification(assignment, artifacts, *, delivery="outputs"):
    # Experiment completion uses the same independent handoff gate as research.
    from overbae.services import experiment_dispatch, research_experiments

    if delivery == "definition":
        research_experiments.require_definition(assignment, artifacts)
        execution = None
    else:
        execution = research_experiments.require_outputs(assignment)
    expected_campaigns = {
        str(item.pk): campaign_binding(item)
        for item in research_evidence.campaigns(assignment, observe=True)
        .select_related("selected_trial__job", "evaluation")
        .filter(
            Q(state="completed")
            | Q(state="selected", final_cell__isnull=True, selected_trial__isnull=False)
        )
    }
    verified, campaigns, verification_records = {}, {}, {}
    for handoff in accepted_verifications(assignment):
        assessment = handoff["verification"]
        passed = handoff["outcome"] == "completed" and assessment.get("verdict") == "passed"
        for item in assessment.get("artifacts", []):
            verified[item["id"]] = item["sha256"] if passed else None
        for item in assessment.get("campaigns", []):
            campaigns[item["id"]] = item if passed else None
        if passed:
            for deliverable in handoff["deliverables"]:
                for item in deliverable.get("artifacts", []):
                    if item["kind"] in {"evaluation", "report"}:
                        verification_records[item["id"]] = item["sha256"]
    # Accepted verification is evidence, not another candidate requiring recursive review.
    candidates = [
        item for item in artifacts if verification_records.get(str(item.pk)) != item.sha256
    ]
    # Narrative reports have an exact-byte fidelity gate in check_completion.
    substantive = [item for item in candidates if item.kind != "report"]
    if not substantive and not expected_campaigns and execution is None:
        substantive = candidates
    expected = {str(item.pk): item.sha256 for item in substantive}
    if execution is not None:
        subjects = experiment_dispatch.verification_subjects(assignment, execution)
        if not any(item["role"] == "execution_receipt" for item in subjects):
            raise InputValidationError(
                "Retain the current flow execution receipt before completing"
            )
        expected.update({item["id"]: item["sha256"] for item in subjects})
    missing_artifacts = [key for key, value in expected.items() if verified.get(key) != value]
    missing_campaigns = [
        key for key, value in expected_campaigns.items() if campaigns.get(key) != value
    ]
    if not (expected or expected_campaigns) or missing_artifacts or missing_campaigns:
        raise InputValidationError(
            "Successful completion requires accepted independent evaluation of the exact candidate artifacts or campaigns"
            f". Missing or stale artifact verification: {missing_artifacts}; campaigns: {missing_campaigns}. "
            "Have the evaluator inspect these exact subjects, return a new passed handoff including "
            "them in reviewed_artifacts/reviewed_campaigns, and accept that handoff before finishing."
        )


@transaction.atomic
def review_handoff(action, request):
    assignment = ResearchAssignment.objects.select_for_update().get(pk=action.agent.assignment_id)
    if action.agent.parent_id:
        raise InputValidationError("Only the research lead accepts handoffs")
    previous = assignment.events.filter(
        kind="handoff_review", payload__handoff=str(request.handoff)
    ).first()
    identity = context_graph.fingerprint(request.model_dump(mode="json"))
    if previous:
        if previous.payload["fingerprint"] != identity:
            raise InputValidationError("This exact handoff already has a different review")
        return {"event": previous.pk, **previous.payload}
    producer = (
        assignment.agents.select_for_update().filter(pk=request.agent, parent__isnull=False).first()
    )
    if (
        producer is None
        or producer.result.get("handoff") != str(request.handoff)
        or producer.state not in {"completed", "unmet", "blocked"}
    ):
        raise InputValidationError("Review the specialist's current submitted handoff")
    evidence = references(assignment, request.evidence)
    payload = {
        **request.model_dump(mode="json"),
        "fingerprint": identity,
        "evidence": evidence,
        "producer": str(producer.pk),
    }
    saved = ResearchEvent.objects.create(
        assignment=assignment, agent=action.agent, kind="handoff_review", payload=payload
    )
    if request.decision == "accepted":
        for consumer in assignment.agents.select_for_update().filter(
            work_order__depends_on__contains=[str(producer.pk)]
        ):
            bind_dependencies(consumer)
    if request.decision == "needs_revision":
        discard_pending_tools(producer)
        producer.state = "ready"
        producer.completed_at = None
        producer.lease = None
        producer.lease_expires_at = None
        producer.save(update_fields=["state", "completed_at", "lease", "lease_expires_at"])
    return {"event": saved.pk, **payload}


def unsettled_handoffs(assignment):
    return [
        str(agent.pk)
        for agent in assignment.agents.filter(parent__isnull=False)
        if agent.result.get("handoff")
        and handoff_status(agent)["state"] not in {"accepted", "rejected", "withdrawn"}
    ]


@transaction.atomic
def transition(agent, *, fence, **changes):
    ResearchAssignment.objects.select_for_update().get(pk=agent.assignment_id)
    locked = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
    if not accepts_response(locked, fence):
        raise InputValidationError(
            "Execution authority changed before this state could be committed"
        )
    for name, value in changes.items():
        setattr(locked, name, value)
    locked.save(update_fields=list(changes))
    if locked.state in {"completed", "unmet", "blocked", "cancelled", "exhausted"}:
        discard_pending_tools(locked)
    return locked


def discard_pending_tools(agent):
    agent.actions.filter(state="pending", tool__in=TOOLS).update(
        state="denied",
        result={"error": "Agent stopped before this action started"},
        cost_usd=0,
        completed_at=timezone.now(),
    )


@transaction.atomic
def fence_stop(agent):
    ResearchAssignment.objects.select_for_update().get(pk=agent.assignment_id)
    locked = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
    locked.state = "cancelled"
    locked.completed_at = timezone.now()
    locked.lease = None
    locked.lease_expires_at = None
    locked.save(update_fields=["state", "completed_at", "lease", "lease_expires_at"])
    discard_pending_tools(locked)
    return locked


def pending_tools(agent):
    return agent.actions.filter(state__in=["pending", "running"], tool__in=TOOLS).order_by(
        "created_at"
    )


@transaction.atomic
def next_tools(agent, *, limit=4):
    ResearchAssignment.objects.select_for_update().get(pk=agent.assignment_id)
    locked = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
    if not accepts_response(locked, agent.lease):
        return []
    pending = list(pending_tools(locked)[:limit])
    selected = []
    for action in pending:
        read = TOOLS[action.tool].execution_effect(action.arguments) == "read"
        if selected and (not read or action.state != "pending"):
            break
        selected.append(action)
        action.state = "running"
        action.started_at = action.started_at or timezone.now()
        action.save(update_fields=["state", "started_at"])
        if not read:
            break
    return selected


def accepts_response(agent, fence):
    return (
        agent.lease == fence
        and agent.state not in {"completed", "unmet", "blocked", "cancelled", "exhausted"}
        and agent.assignment.state == "running"
        and ready(agent)
    )
