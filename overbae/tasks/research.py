from celery import shared_task

from overbae.models import ExperimentExecution, ResearchAction, ResearchAgent, ResearchAssignment


@shared_task(acks_late=True, time_limit=1320, soft_time_limit=1300)
def predict_row(attempt_id):
    from overbae.services import experiment_predictions

    experiment_predictions.execute(attempt_id)


@shared_task(acks_late=True, time_limit=1320, soft_time_limit=1300)
def execute_component(execution_id):
    from overbae.services import component_execution

    component_execution.execute(execution_id)


@shared_task(acks_late=True, time_limit=240, soft_time_limit=220)
def advance(agent_id):
    from overbae.services import research_orchestration

    research_orchestration.advance(agent_id)


@shared_task(acks_late=True, time_limit=240, soft_time_limit=220)
def advance_flow(execution_id):
    from overbae.services import experiment_engine

    experiment_engine.advance(execution_id)


@shared_task
def dispatch_wakes():
    from overbae.services import research_wakes

    research_wakes.deliver()


@shared_task
def reconcile():
    from overbae.services import (
        research_agent,  # Training services import API serializers.
        research_qualification,
        research_wakes,
    )

    research_wakes.deliver()
    for assignment in ResearchAssignment.objects.select_related("project", "created_by").iterator(
        chunk_size=100
    ):
        research_agent.reconcile(assignment)
    for identifier in ExperimentExecution.objects.filter(assignment__state="running").values_list(
        "pk", flat=True
    ):
        advance_flow.delay(str(identifier))
    for identifier in (
        ResearchAgent.objects.filter(assignment__state="running", state__in=["ready", "waiting"])
        .values_list("pk", flat=True)
        .iterator(chunk_size=100)
    ):
        advance.delay(str(identifier))
    for action in ResearchAction.objects.filter(
        tool="qualification", state__in=["pending", "running"]
    ):
        if action.state == "pending":
            qualify.delay(str(action.pk))
        else:
            research_qualification.reconcile(action)


@shared_task(acks_late=True, time_limit=240, soft_time_limit=220)
def qualify(action_id):
    from overbae.services import research_qualification  # Training services import API serializers.

    research_qualification.execute(action_id)
