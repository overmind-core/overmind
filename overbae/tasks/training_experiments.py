from overbae.jobs import task
from overbae.models import TrainingExperiment
from overbae.services.datasets import heartbeat


@task(
    "compute-interactive",
    deadline=1200,
    recheck=heartbeat.STALE_SECONDS,
    about="TrainingExperiment.project",
)
def prepare_experiment(identifier):
    # Serializers load training task modules while importing the service.
    from overbae.services.training_experiments import prepare

    prepare(TrainingExperiment.objects.get(pk=identifier))
    return heartbeat.next_look(TrainingExperiment.objects, identifier)


@task("background", recheck=60, about="TrainingExperiment.project")
def follow_experiment(identifier):
    """Copy the state of a launched experiment from its runs and its evaluation."""
    from overbae.services.training_experiments import OPEN, reconcile

    reconcile(TrainingExperiment.objects.get(pk=identifier))
    waiting = TrainingExperiment.objects.filter(pk=identifier, state__in=OPEN)
    return 30 if waiting.exists() else None
