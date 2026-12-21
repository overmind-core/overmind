from procrastinate import RetryStrategy

from overbae.jobs import task
from overbae.models import DeployedModel, OperationalRun
from overbae.services import inference_requests
from overbae.services.provider_progress import collect


@task("interactive", recheck=60, about="InferenceRequest.project")
def inspect_inference_request(request_id):
    inference_requests.advance(request_id)
    return inference_requests.next_look(request_id)


@task(
    "background",
    once=True,
    retry=RetryStrategy(max_attempts=5, wait=60),
    about="OperationalRun.project",
)
def collect_operation_progress(operation_id):
    run = OperationalRun.objects.filter(pk=operation_id).first()
    if run is None:
        return
    context = run.collection
    deployed = (
        DeployedModel.objects.filter(pk=context["deployment_id"], project_id=run.project_id).first()
        if context.get("deployment_id")
        else None
    )
    collect(run, environment=context["environment"], call_id=context["call_id"], deployed=deployed)
