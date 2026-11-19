from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.models import ExperimentExecution, ResearchAction
from overbae.services import (
    context_graph,
    experiment_engine,
    research,
    research_benchmarks,
    research_evidence,
    training_campaigns,
)
from overbae.services.research_contract import Artifact


def owned(assignment):
    return research_evidence.flows(assignment).select_related("execution", "execution__revision")


def verification_subjects(assignment, run):
    allocation = ResearchAction.objects.filter(
        agent__assignment=assignment,
        agent__parent__isnull=True,
        tool="flow_allocation",
        state="completed",
        request_key=f"flow-allocation:{run.specification['task']['controller_action']}",
    ).first()
    receipt = assignment.artifacts.filter(
        pk=allocation.result.get("artifact") if allocation else None,
    ).first()
    return [
        *(
            [{"id": str(receipt.pk), "sha256": receipt.sha256, "role": "execution_receipt"}]
            if receipt
            else []
        ),
        *[
            {
                "id": value["artifact"],
                "sha256": value["fingerprint"],
                "role": "output",
                "port": port,
            }
            for port, value in run.result.get("outputs", {}).items()
            if value.get("artifact")
        ],
    ]


def observations(assignment, *, include_reports=False):
    return [
        {
            "run": str(run.pk),
            "state": run.state,
            "revision": run.execution.revision.number,
            "receipt": next(
                (
                    str(value)
                    for value in assignment.artifacts.filter(
                        metadata__flow_run=str(run.pk)
                    ).values_list("pk", flat=True)
                ),
                None,
            ),
            "outputs": {
                port: {
                    key: value
                    for key, value in binding.items()
                    if include_reports or key != "report"
                }
                for port, binding in run.result.get("outputs", {}).items()
            },
            "verification_subjects": verification_subjects(assignment, run),
            "failed_nodes": run.result.get("failed_nodes", []),
            "nodes": list(run.execution.nodes.values("node", "state", "error")),
        }
        for run in owned(assignment)
    ]


@transaction.atomic
def launch(action, request, revision):
    # The task imports the executor at delivery, after this transaction commits.
    from overbae.tasks.research import advance_flow

    agent = action.agent
    if agent.parent_id:
        raise InputValidationError("Only the research lead admits flow execution")
    allocation = research.claim(
        agent,
        f"flow-allocation:{action.pk}",
        "flow_allocation",
        action.arguments,
    )
    if allocation.state == "denied":
        raise InputValidationError(allocation.result["error"])
    previous = (
        owned(agent.assignment)
        .filter(specification__task__controller_action=str(action.pk))
        .first()
    )
    if previous:
        return {"run": str(previous.pk), "state": previous.state}
    allowance = research.allowance(agent.assignment)
    seconds = min(request.max_seconds, allowance["remaining_seconds"])
    if seconds < 60:
        raise InputValidationError("There is insufficient time remaining to execute the flow")
    run = experiment_engine.start(
        revision.experiment,
        agent.assignment.created_by,
        revision=revision.number,
        request_key=str(action.pk),
        parameters=request.parameters,
        budget={"max_seconds": seconds},
        controller=action,
        reuse_run=request.reuse_run,
        rerun_from=request.rerun_from,
    )
    allocation.result = {"run": str(run.pk)}
    allocation.state = "running"
    allocation.save(update_fields=["result", "state"])
    transaction.on_commit(lambda: advance_flow.delay(str(run.pk)))
    return {
        "run": str(run.pk),
        "state": run.state,
        "revision": revision.number,
    }


@transaction.atomic
def reopen_allocation(run):
    controller = run.specification["task"].get("controller_action")
    if not controller:
        return
    owner = ResearchAction.objects.select_related("agent__assignment").get(pk=controller)
    assignment = type(run).objects.select_for_update().get(pk=owner.agent.assignment_id)
    if assignment.state != "running" or not research.authorized(assignment):
        raise InputValidationError("The controlling research assignment is no longer active")
    allocation = owner.agent.actions.select_for_update().get(
        request_key=f"flow-allocation:{controller}"
    )
    allocation.state, allocation.cost_usd = "running", None
    allocation.save(update_fields=["state", "cost_usd"])


def reconcile(assignment, *, stopping=False):
    settled = True
    for run in owned(assignment):
        if not reconcile_run(assignment, run, stopping=stopping):
            settled = False
    return settled


@transaction.atomic
def reconcile_run(assignment, run, *, stopping=False):
    ExperimentExecution.objects.select_for_update().get(pk=run.pk)
    run.refresh_from_db()
    controller = ResearchAction.objects.get(pk=run.specification["task"]["controller_action"])
    if controller.state == "unknown":
        research.complete(
            controller,
            {"run": str(run.pk), "state": run.state, "revision": run.execution.revision.number},
            cost=0,
        )
    if stopping and run.state not in research.TERMINAL:
        research.stop(run)
    if run.state not in research.TERMINAL:
        return False
    allocation = assignment.agents.get(parent__isnull=True).actions.get(
        request_key=f"flow-allocation:{run.specification['task']['controller_action']}"
    )
    for campaign in run.campaigns.filter(state__in=["stopping", "stopped"]):
        training_campaigns.settle_unstarted(campaign)
    if allocation.cost_usd is None and unsubmitted(run):
        allocation.cost_usd = 0
        allocation.save(update_fields=["cost_usd"])
    # Provider settlements can arrive after the execution receipt is complete.
    committed = research.number(research.allowance(run)["committed_usd"])
    if allocation.reservation_usd != committed:
        allocation.reservation_usd = committed
        allocation.save(update_fields=["reservation_usd"])
    if allocation.state != "completed":
        costs = research.recorded_costs(run)
        record = {
            "run": str(run.pk),
            "state": run.state,
            "definition": run.execution.fingerprint,
            "revision": run.execution.revision.number,
            "parameters": run.execution.parameters,
            "result": run.result,
            "nodes": list(
                run.execution.nodes.order_by("scope_id", "node", "attempt").values(
                    "node", "scope_id", "attempt", "state", "inputs", "outputs", "error"
                )
            ),
        }
        receipt = research.claim(
            allocation.agent,
            f"flow-receipt:{run.pk}:{context_graph.fingerprint(record)}",
            "flow_receipt",
            record,
        )
        artifact = research.retain(
            receipt,
            Artifact(
                path=f"flow/{run.pk}/receipt.json",
                title=f"Flow r{run.execution.revision.number} execution",
                kind="report",
                metadata={"flow_run": str(run.pk), "definition": run.execution.fingerprint},
            ),
            context_graph.canonical(record).encode(),
        )
        research.complete(receipt, research.artifact_record(artifact), cost=0)
        research.complete(
            allocation,
            {
                "run": str(run.pk),
                "state": run.state,
                "costs": costs,
                "artifact": str(artifact.pk),
            },
            cost=costs["all_in_actual_usd"],
        )
    return True


def unsubmitted(run):
    # Native launchers and the document dispatcher share the tool registry.
    from overbae.services import research_tools

    actions = ResearchAction.objects.filter(agent__assignment=run)
    if any(
        action.tool not in {"benchmark", "training", "platform"}
        or action.state not in {"failed", "denied"}
        or action.cost_usd != 0
        or action.reservation_usd != 0
        for action in actions
    ):
        return False
    pipelines, partitions = research_tools.owned_work(run)
    return not (
        run.campaigns.exists()
        or research_benchmarks.plans(run).exists()
        or pipelines.exists()
        or partitions.exists()
    )
