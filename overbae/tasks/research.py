import logging

from django.db.models import Q
from procrastinate import RetryStrategy
from temporalio.service import RPCError

from overbae.jobs import enqueue, failure_level, recovered, task
from overbae.models import ResearchAgent, ResearchAssignment, ResearchExperiment

logger = logging.getLogger(__name__)


@task("background", deadline=1300, about="PredictionAttempt.row__prediction_set__project")
def predict_row(attempt_id):
    from overbae.services import experiment_predictions

    experiment_predictions.execute(attempt_id)


@task("background", deadline=1300, about="ComponentExecution.action__agent__assignment__project")
def execute_component(execution_id):
    from overbae.services import component_execution

    component_execution.execute(execution_id)


@task(
    "control",
    retry=RetryStrategy(max_attempts=5, exponential_wait=2, retry_exceptions=[RPCError, OSError]),
    about="ResearchAgent.assignment__project",
)
def advance(agent_id, wake=True):
    from overbae.services import research, research_orchestration

    if not ResearchAgent.objects.filter(pk=agent_id).exclude(state__in=research.TERMINAL).exists():
        return
    # A wake reaches the agent's workflow at once. Without one, a workflow that is already
    # running is left asleep and only a missing one is started.
    (research_orchestration.nudge if wake else research_orchestration.ensure)(agent_id)


@task("interactive", deadline=220, alone=True, about="ResearchAssignment.project")
def advance_flow(execution_id):
    from overbae.services import experiment_engine

    experiment_engine.advance(execution_id)


@task("control", deadline=220, recheck=60, about="ResearchAssignment.project")
def follow_run(assignment_id):
    """Look at one research run until its cleanup is complete: its deadline, its stop, its
    native work, and the agents and flow that an event did not wake."""
    from overbae.services import research_agent, research_qualification

    run = (
        ResearchAssignment.objects.filter(
            Q(cleanup_completed_at__isnull=True) | Q(state="running"), pk=assignment_id
        )
        .select_related("project", "created_by")
        .first()
    )
    if run is None:
        return None
    if run.cleanup_completed_at is None:
        try:
            research_agent.reconcile(run)
        except Exception:
            # The run's agents and flow go on; the next look settles it again.
            logger.log(
                failure_level(f"research:{assignment_id}", 60),
                "Research reconciliation failed for assignment %s",
                assignment_id,
                exc_info=True,
            )
        else:
            recovered(f"research:{assignment_id}")
    for action in research_qualification.pending_actions([assignment_id]).select_related(
        "agent__assignment"
    ):
        research_qualification.reconcile(action)
    run.refresh_from_db()
    if run.state != "running":
        if run.cleanup_completed_at:
            return None
        return 2 if run.state == "stopping" else 15
    if hasattr(run, "execution"):
        enqueue(advance_flow, run.pk)
        return 5
    for agent in run.agents.filter(state__in=["ready", "waiting"]):
        enqueue(advance, agent.pk, wake=research_agent.wake_needed(agent))
    return 15


@task("background", recheck=120, about="ResearchExperiment.project")
def follow_triggers(experiment_id):
    """Match an experiment's events and schedules to its triggers, and start what they fire."""
    from overbae.services import research_triggers

    return research_triggers.look(ResearchExperiment.objects.filter(pk=experiment_id))


@task("compute-batch", deadline=220, recheck=300, about="ResearchAction.agent__assignment__project")
def qualify(action_id):
    """Run a qualification once, then look at it until its sandbox has ended."""
    from overbae.services import research_qualification  # Training services import API serializers.

    research_qualification.execute(action_id)
    unsettled = research_qualification.pending_actions().filter(pk=action_id)
    if action := unsettled.select_related("agent__assignment").first():
        research_qualification.reconcile(action)
    return 60 if unsettled.exists() else None
