from overbae.jobs import task
from overbae.models import DataExploration
from overbae.services.datasets import exploration, heartbeat


@task(
    "compute-batch", deadline=1200, recheck=heartbeat.STALE_SECONDS, about="DataExploration.project"
)
def explore(identifier):
    exploration.advance(identifier)
    return heartbeat.next_look(DataExploration.objects, identifier)
