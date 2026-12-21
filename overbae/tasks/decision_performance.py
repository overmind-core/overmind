from overbae.jobs import task
from overbae.models import DecisionPerformanceRun
from overbae.services import decision_performance
from overbae.services.datasets import heartbeat


@task(
    "background",
    deadline=1200,
    recheck=heartbeat.STALE_SECONDS,
    about="DecisionPerformanceRun.project",
)
def measure(run_id):
    decision_performance.advance(run_id)
    return heartbeat.next_look(DecisionPerformanceRun.objects, run_id)
