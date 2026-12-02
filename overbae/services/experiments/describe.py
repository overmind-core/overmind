"""An experiment and its runs as the Console, MCP and the experiment's agent read them."""

import json
from decimal import Decimal

from django.db.models import Count, Prefetch

from overbae.models import (
    Cell,
    EvalRunRow,
    Experiment,
    ExperimentRun,
    ExperimentStep,
    FinetuningJob,
)
from overbae.services.assistant import threads
from overbae.services.datasets import partition_plans
from overbae.services.experiments import document as flow
from overbae.services.experiments import records

ACTIVE = (ExperimentRun.State.RUNNING, ExperimentRun.State.STOPPING)
# Runs the agent's brief carries; older ones it reads with inspect_experiment.
BRIEF_RUNS = 3
# Pinned versions the brief profiles; the rest the agent reads with tools.
BRIEF_DATASETS = 4
# A run's state in get_job's terms: an incomplete run failed, a stopped one was cancelled.
JOB_STATUS = {ExperimentRun.State.UNMET: "failed", ExperimentRun.State.STOPPED: "cancelled"}


def experiment(found: Experiment) -> dict:
    return experiments([found])[0]


def experiments(found: list[Experiment]) -> list[dict]:
    """Each experiment with its top-level runs counted, in three queries for the page."""
    top = ExperimentRun.objects.filter(experiment__in=found, parent=None)
    counts = dict(
        top.order_by().values("experiment").annotate(n=Count("pk")).values_list("experiment", "n")
    )
    running = set(top.filter(state__in=ACTIVE).values_list("experiment", flat=True))
    latest = {
        run.experiment_id: run
        for run in top.select_related("revision")
        .order_by("experiment_id", "-number")
        .distinct("experiment_id")
    }
    return [
        {
            "id": str(item.pk),
            "project": str(item.project_id),
            "name": item.name,
            "objective": item.objective,
            "version": item.version,
            "running": item.pk in running,
            "runs": counts.get(item.pk, 0),
            "last_run": summary(latest[item.pk]) if item.pk in latest else None,
            "created_at": item.created_at,
            "updated_at": item.updated_at,
        }
        for item in found
    ]


def job_status(run: ExperimentRun) -> str:
    return JOB_STATUS.get(run.state, run.state)


def progress(run: ExperimentRun) -> dict:
    """How many stages are in each state, from each stage's newest attempt."""
    counts: dict[str, int] = {}
    for item in _stage_states(run):
        counts[item["state"]] = counts.get(item["state"], 0) + 1
    return {"stages": len(run.revision.document["nodes"]), "by_state": counts}


def summary(run: ExperimentRun) -> dict:
    return {
        "id": str(run.pk),
        "number": run.number,
        "revision": run.revision.number,
        "state": run.state,
        "origin": run.origin,
        "created_at": run.created_at,
        "ended_at": run.ended_at,
        "reason": run.result.get("reason", ""),
    }


def step(found: ExperimentStep) -> dict:
    return {
        "id": str(found.pk),
        "node": found.node,
        "attempt": found.attempt,
        "state": found.state,
        "inputs": found.inputs,
        "outputs": found.outputs,
        "receipts": found.receipts,
        "calls": found.calls,
        "error": found.error,
        "reused_from": str(found.reused_from_id) if found.reused_from_id else None,
        "started_at": found.started_at,
        "ended_at": found.ended_at,
        "children": [summary(child) for child in found.children.all()],
    }


def run(found: ExperimentRun) -> dict:
    return {
        **summary(found),
        "experiment": str(found.experiment_id),
        "parameters": found.parameters,
        "deadline": found.deadline,
        "checked_at": found.checked_at,
        "plan": found.result.get("plan", []),
        "outputs": found.result.get("outputs", []),
        "label": found.result.get("label", ""),
        "parent_step": str(found.parent_id) if found.parent_id else None,
        "created_by": found.created_by.email,
        "steps": [
            step(item)
            for item in found.steps.prefetch_related(
                Prefetch(
                    "children",
                    queryset=ExperimentRun.objects.select_related("revision").order_by("number"),
                )
            )
        ],
    }


def _stage_states(found: ExperimentRun) -> list[dict]:
    latest: dict[str, ExperimentStep] = {}
    for item in found.steps.order_by("attempt"):
        latest[item.node] = item
    return [
        {
            "node": item.node,
            "state": item.state,
            **({"error": item.error} if item.error else {}),
            **({"outputs": item.outputs} if item.outputs else {}),
        }
        for item in latest.values()
    ]


def brief(found: Experiment) -> dict:
    """What the experiment's agent reads with a message, in JSON types: the flow it would
    edit, what a run still needs, and how the latest runs went."""
    document = records.current(found)
    runs = found.runs.filter(parent=None).select_related("revision").order_by("-number")
    out = {
        "experiment": {
            "id": str(found.pk),
            "name": found.name,
            "objective": found.objective,
            "version": found.version,
        },
        "flow": document,
        "notes": found.notes,
        "datasets": _pinned(found.project, document),
        "problems": flow.problems(document),
        "runs": [{**summary(item), "stages": _stage_states(item)} for item in runs[:BRIEF_RUNS]],
        "triggers": triggers(found),
    }
    return json.loads(json.dumps(out, default=str))


def _pinned(project, document) -> list[dict]:
    """The first versions the flow pins, profiled, so the agent's first step is work. A final
    holdout is never profiled for an agent."""
    cells = {item["cell"] for item in records.pinned_datasets(project, document)}
    found = (
        Cell.objects.select_related("dataset__capability")
        .filter(pk__in=cells)
        .exclude(pk__in=partition_plans.sealed(cells))
    )
    return [
        threads.dataset_brief(cell) for cell in found.order_by("dataset__name")[:BRIEF_DATASETS]
    ]


def spend(found: Experiment, since=None) -> dict:
    """What the experiment's work cost as measured, in USD, and the parts no record prices:
    an unmeasured part is named, never estimated."""
    unknown, total = set(), Decimal(0)
    events = found.assistant_thread.events.all()
    roots = found.runs.filter(parent=None).values_list("pk", flat=True)
    steps = ExperimentStep.objects.filter(run__in=records.run_tree(roots))
    if since is not None:
        events, steps = events.filter(created_at__gte=since), steps.filter(started_at__gte=since)
    if events.filter(kind="tool_result", payload__name="run_python").exists():
        unknown.add("workspace time")
    for cost in events.filter(kind__in=["assistant", "summary"]).values_list(
        "payload__usage__response_cost", flat=True
    ):
        if isinstance(cost, int | float):
            total += Decimal(str(cost))
        else:
            unknown.add("agent calls priced later")
    receipts = [
        r for found_receipts in steps.values_list("receipts", flat=True) for r in found_receipts
    ]
    jobs = [r["id"] for r in receipts if r.get("kind") == "finetune_job"]
    for cost in FinetuningJob.objects.filter(pk__in=jobs).values_list("cost_usd", flat=True):
        if cost is None:
            unknown.add("training not priced yet")
        else:
            total += cost
    runs = [r["id"] for r in receipts if r.get("kind") == "eval_run"]
    if runs:
        unknown.add("evaluation judging")
        for cost in EvalRunRow.objects.filter(run__in=runs).values_list(
            "metadata__cost", flat=True
        ):
            if isinstance(cost, int | float):
                total += Decimal(str(cost))
    named = {"native_evaluation": "decision evaluation", "deployment": "serving"}
    unknown |= {named[r["kind"]] for r in receipts if r.get("kind") in named}
    return {"measured_usd": float(round(total, 4)), "unknown": sorted(unknown)}


def triggers(found: Experiment) -> list[dict]:
    return [
        {
            "id": str(trigger.pk),
            "kind": trigger.kind,
            "instruction": trigger.instruction,
            "hours": trigger.hours,
            "capability": str(trigger.capability_id) if trigger.capability_id else None,
            "threshold": trigger.threshold,
            "sends": trigger.sends,
            "max_sends": trigger.max_sends,
            "max_spend_usd": trigger.max_spend_usd,
            "next_at": trigger.next_at,
            "last_sent_at": trigger.last_sent_at,
        }
        for trigger in found.triggers.filter(deleted_at=None)
    ]
