from uuid import UUID

from django.db.models import Value
from django.utils import timezone
from pydantic import Field

from overbae.core.errors import InputValidationError
from overbae.models import AgentWorkflowInvocation, EvalSet
from overbae.services import context_graph, eval_set_drafts
from overbae.services.agents import findings, product_comparisons, receipts
from overbae.services.platform_operations import records
from overbae.services.platform_operations.contracts import (
    Arguments,
    EvaluationSetID,
    Operation,
    Result,
)
from overbae.services.research_contract import EvalCriterion


class ComparisonHistory(Arguments):
    protocol: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    invocation: UUID | None = None
    service: str = Field(
        default="",
        max_length=255,
        description="Select protocols frozen for this exact product service",
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=5, ge=1, le=20)


class ComparisonHistoryResult(Result):
    comparisons: list[dict]
    total: int
    frozen_protocols: int


def inspect_comparisons(caller, args):
    runs = AgentWorkflowInvocation.objects.filter(
        task__project=caller.project, revision__document__nodes__contains=[{"kind": "compare"}]
    ).select_related("task", "execution", "revision")
    native = product_comparisons.native_history(caller.project)
    if args.invocation:
        native = native.filter(pk=args.invocation)
        runs = runs.filter(pk=args.invocation)
    if args.protocol:
        native = native.filter(result__plan__product_protocol__fingerprint=args.protocol)
        runs = runs.filter(plan__product_protocol__fingerprint=args.protocol)
    if args.service:
        native = native.filter(result__plan__product_protocol__service=args.service)
        runs = runs.filter(plan__product_protocol__service=args.service)
    count = native.count()
    total = runs.count() + count
    frozen = runs.filter(plan__has_key="product_protocol").count()
    frozen += count
    ordering = ("created_at", "pk", "kind")
    native_keys = native.order_by().annotate(kind=Value("evaluation")).values_list(*ordering)
    archived_keys = runs.order_by().annotate(kind=Value("archived")).values_list(*ordering)
    page = list(
        native_keys.union(archived_keys, all=True).order_by("-created_at", "pk")[
            args.offset : args.offset + args.limit
        ]
    )
    actions = native.in_bulk([key for _, key, kind in page if kind == "evaluation"])
    archived = runs.in_bulk([key for _, key, kind in page if kind == "archived"])
    comparisons = []
    for _, key, kind in page:
        if kind == "evaluation":
            action = actions[key]
            comparisons.append(
                {
                    "action": str(key),
                    "task": str(action.run.task_id),
                    "state": action.result.get("state", action.state),
                    "protocol": action.result["plan"]["product_protocol"]["fingerprint"],
                    "evaluation_runs": action.result.get("runs", []),
                    "product_verdict": product_comparisons.native_verdict(action, caller.project),
                }
            )
        else:
            i = archived[key]
            comparisons.append(
                {
                    "invocation": str(i.pk),
                    "task": str(i.task_id),
                    "revision": i.revision.number,
                    "execution": str(i.execution_id) if i.execution_id else None,
                    "state": i.execution.state if i.execution_id else i.state,
                    "protocol": i.plan.get("product_protocol", {}).get("fingerprint"),
                    "product_verdict": product_comparisons.verdict(i),
                }
            )
    return {
        "total": total,
        "scope": args.model_dump(mode="json", exclude_none=True),
        "frozen_protocols": frozen,
        **(
            {
                "product_verdict": product_comparisons.inconclusive(
                    "No product comparison protocol was frozen in the selected scope"
                )
            }
            if not frozen
            else {}
        ),
        "next_offset": args.offset + args.limit if total > args.offset + args.limit else None,
        "comparisons": comparisons,
    }


class EvaluationSet(Arguments):
    eval_set: EvaluationSetID
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=50)


def inspect(caller, args):
    suite = EvalSet.objects.filter(project=caller.project, pk=args.eval_set).first()
    if suite is None:
        raise InputValidationError("Select an evaluation set in this project")
    criteria = suite.matrix_snapshot()
    end = args.offset + args.limit
    return {
        "grading_criteria": criteria[args.offset : end],
        "criteria_fingerprint": context_graph.fingerprint(criteria),
        "criteria_count": len(criteria),
        "next_offset": end if end < len(criteria) else None,
        "id": str(suite.pk),
        "name": suite.name,
        "capability": str(suite.capability_id) if suite.capability_id else None,
        "observed_at": timezone.now().isoformat(),
        "updated_at": suite.updated_at.isoformat(),
        "offline_criteria_count": len(suite.criteria) if suite.criteria is not None else None,
        "evaluators": [
            f"evaluator:{pk}"
            for pk in suite.rows.filter(project=caller.project)
            .order_by("pk")
            .values_list("pk", flat=True)
        ],
    }


def check_read(caller, action, request):
    return findings.check_current_read(
        caller, action, request, inspect, ignored_fields=("observed_at",)
    )


def inspection_stamps(action, presented):
    proof = findings.read_inspection_stamps(action, presented)
    criteria = action.result.get("grading_criteria")
    if (
        criteria is not None
        and len(criteria) == action.result.get("criteria_count")
        and context_graph.fingerprint(criteria) == action.result.get("criteria_fingerprint")
        and receipts.confirms_observation(
            presented,
            {
                key: action.result[key]
                for key in ("id", "grading_criteria", "criteria_count", "criteria_fingerprint")
            },
        )
    ):
        proof[f"eval_set:{action.result['id']}"] = action.result["criteria_fingerprint"]
    return proof


class EvaluationDesign(Arguments):
    name: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1)
    criteria: list[EvalCriterion] = Field(min_length=1, max_length=20)


class ProposedEvaluation(Result):
    plan: dict
    reference: str


def draft(caller, args):
    definition = eval_set_drafts.draft(
        caller.project,
        caller.task.created_by,
        eval_set=None,
        name=args.name,
        description=args.description,
        criteria=[c.model_dump(exclude_none=True) for c in args.criteria],
    )
    definition["input_fingerprint"] = context_graph.fingerprint(args.model_dump(mode="json"))
    return {
        "plan": {**definition, "fingerprint": context_graph.fingerprint(definition)},
        "reference": f"action:{caller.action.pk}",
    }


def draft_artifact(result):
    return {"artifact": [result["reference"]]} if result.get("reference") else {}


def retained_draft(caller, action):
    findings.require_read_scope(caller)
    receipts.readable(caller, action.pk)
    proposal = dict(action.result.get("plan", {}))
    fingerprint = proposal.pop("fingerprint", None)
    if (
        action.state != "succeeded"
        or action.operation != "propose_evaluation"
        or action.result.get("reference") != f"action:{action.pk}"
        or fingerprint != context_graph.fingerprint(proposal)
        or proposal.get("input_fingerprint")
        != context_graph.fingerprint(action.arguments.get("validated_parameters"))
    ):
        raise InputValidationError("The retained evaluation draft is unavailable")
    return {**proposal, "fingerprint": fingerprint}


def check_draft(caller, action, request):
    proposal = retained_draft(caller, action)
    return findings.certify_outputs(
        action,
        request,
        draft_artifact(action.result),
        {f"action:{action.pk}": proposal["fingerprint"]},
    )


def inspect_draft(caller, action, reference):
    selection = findings.OutputSelection(
        validator="artifact.retained.v1", references=[reference], validity="pinned_snapshot"
    )
    return findings.inspected_output(
        reference, check_draft(caller, action, selection), retained_draft(caller, action)
    )


class PublishedEvaluation(Result):
    plan: dict
    eval_set: str | None = None
    criteria_fingerprint: str | None = None


def publish(action):
    task = action.run.task
    proposal = action.result["plan"]
    suite = eval_set_drafts.apply(task.project, task.created_by, proposal, proposal["criteria"])
    action.result.update(
        eval_set=str(suite.pk),
        state="completed",
        criteria_fingerprint=context_graph.fingerprint(suite.matrix_snapshot()),
    )
    action.save(update_fields=["result"])


def suite_artifact(result):
    return {"artifact": [f"eval_set:{result['eval_set']}"]} if result.get("eval_set") else {}


def check_publication(caller, action, request):
    if action.result.get("state") != "completed":
        return findings.unavailable(
            "publication_incomplete", "The evaluation set has not been published"
        )
    findings.require_read_scope(caller)
    evidence = suite_artifact(action.result)
    if records.visible_outputs(caller, evidence) != evidence:
        return findings.unavailable("output_unavailable", "The evaluation set is unavailable")
    suite = EvalSet.objects.get(project=caller.project, pk=action.result["eval_set"])
    fingerprint = context_graph.fingerprint(suite.matrix_snapshot())
    if fingerprint != action.result.get("criteria_fingerprint"):
        return findings.unavailable("changed_criteria", "The published evaluation criteria changed")
    return findings.certify_outputs(
        action, request, evidence, {f"eval_set:{suite.pk}": fingerprint}
    )


class EvaluationMetadata(Result):
    name: str | None = None
    grading_criteria: list[dict] | None = None
    criteria_fingerprint: str | None = None
    id: str
    evaluators: list[str]
    offline_criteria_count: int | None


OPERATIONS = (
    Operation(
        "inspect_product_comparisons",
        "Inspect frozen product protocols and archived workflow comparisons. For paired evaluations, use read_project_records with kind=evaluation_run and query set to the candidate model ID. Zero frozen protocols does not rule out saved diagnostic scores.",
        ComparisonHistory,
        inspect_comparisons,
        ComparisonHistoryResult,
    ),
    Operation(
        "publish_evaluation_set",
        "Create a reusable grading suite from validated grading criteria. Pass its eval_set ID to evaluate to score a dataset version.",
        EvaluationDesign,
        draft,
        PublishedEvaluation,
        "propose",
        "bot",
        start_action=publish,
        acceptance_validators=("artifact.retained.v1",),
        check_acceptance=check_publication,
        receipt_fields=("eval_set", "criteria_fingerprint", "plan"),
        artifact_fields=("eval_set",),
        output_kinds=("artifact",),
        outputs=suite_artifact,
    ),
    Operation(
        "propose_evaluation",
        "Retain a validated draft evaluation with named grading criteria. The proposal can be reviewed without running a judge or publishing the suite.",
        EvaluationDesign,
        draft,
        ProposedEvaluation,
        "propose",
        "bot",
        acceptance_validators=("artifact.retained.v1",),
        check_acceptance=check_draft,
        inspect_output=inspect_draft,
        receipt_fields=("plan", "reference"),
        artifact_fields=("reference",),
        output_kinds=("artifact",),
        outputs=draft_artifact,
    ),
    Operation(
        "inspect_evaluation_set",
        "Resolve an evaluation set to its governing capability and evaluator references.",
        EvaluationSet,
        inspect,
        EvaluationMetadata,
        acceptance_validators=("receipt.read.v1",),
        check_acceptance=check_read,
        inspection_stamps=inspection_stamps,
        evidence_fields=("name", "id", "criteria_count", "criteria_fingerprint"),
        receipt_fields=(
            "name",
            "id",
            "capability",
            "observed_at",
            "updated_at",
            "offline_criteria_count",
            "criteria_count",
            "criteria_fingerprint",
            "next_offset",
            "evaluators",
        ),
        receipt_collection="grading_criteria",
    ),
)
