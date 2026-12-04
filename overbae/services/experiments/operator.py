"""The experiment's agent hears about its runs: a run that ends, or a trigger that fires, is
a message in the experiment's conversation. The agent reads it as any message, so it can
explain the result, repair the flow and start again within the runs it may start alone."""

from overbae.models import AssistantInput, ExperimentRun, ExperimentStep
from overbae.services.assistant import threads, turn

Origin = AssistantInput.Origin
ENDED = {
    ExperimentRun.State.COMPLETED: "completed",
    ExperimentRun.State.UNMET: "ended incomplete",
    ExperimentRun.State.STOPPED: "stopped",
}
RETRY = {True: ", retryable", False: ", not retryable"}


def notify(experiment, user, *, origin: str, text: str, request_key: str):
    """Queue a notice for the experiment's agent, sent as ``user``: the turn acts with their
    access. Nothing is sent for a person who left the project, nor to a deleted
    experiment."""
    thread = getattr(experiment, "assistant_thread", None)
    if (
        thread is None
        or experiment.deleted_at is not None
        or not experiment.project.memberships.filter(user=user).exists()
    ):
        return None
    message = threads.send(thread, user, request_key=request_key, text=text, origin=origin)
    turn.wake(thread)
    return message


def run_ended(run: ExperimentRun):
    lines = [f"Run {run.number} {ENDED[run.state]}."]
    if run.result.get("reason"):
        lines.append(run.result["reason"])
    # A retried stage's earlier attempts stay in the history, not in the notice.
    for step in run.steps.order_by("node", "-attempt").distinct("node"):
        if step.state in (ExperimentStep.State.FAILED, ExperimentStep.State.CANCELLED):
            failure = step.report.get("failure") or {}
            retry = RETRY.get(failure.get("retryable"), "")
            kind = f" ({failure['code']}{retry})" if failure else ""
            lines.append(f"- {step.node}{kind}: {step.error or step.state}")
            if failure.get("exception") and failure["exception"] not in step.error:
                lines.append(f"  Last exception: {failure['exception']}")
    return notify(
        run.experiment,
        run.created_by,
        origin=Origin.RUN,
        text="\n".join(lines),
        # A retried run ends again: each end is its own notice.
        request_key=f"run-ended:{run.pk}:{run.ended_at.isoformat()}",
    )
