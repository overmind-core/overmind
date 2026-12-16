from celery import shared_task

from overbae.models import TrainingExperiment


@shared_task(
    name="overbae.tasks.training_experiments.prepare_experiment",
    soft_time_limit=1200,
    time_limit=1260,
)
def prepare_experiment(identifier):
    # Consume messages submitted before retirement without admitting work.
    return None


@shared_task(name="overbae.tasks.training_experiments.reconcile")
def reconcile():
    # The service imports this task through API serializers.
    from overbae.services.training_experiments import reconcile as reconcile_experiment

    for experiment in TrainingExperiment.objects.filter(
        state__in=["launched", "training", "evaluating", "incomplete"]
    ):
        reconcile_experiment(experiment)
