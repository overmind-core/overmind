from overbae.jobs import task
from overbae.models import FinetuningJob
from overbae.services import dedicated, deployment, finetuning_eval, model_activation


@task("background", recheck=60, about="DeployedModel.project")
def advance_model_deployment(deployment_id):
    deployment.advance_deployment(deployment_id)
    return deployment.next_look(deployment_id)


@task("background", recheck=60, about="DedicatedDeployment.project")
def advance_dedicated_deployment(deployment_id):
    dedicated.advance(deployment_id)
    return dedicated.next_look(deployment_id)


@task("background", recheck=60, about="ModelActivation.capability__project")
def advance_model_activation(activation_id):
    model_activation.advance_activation(activation_id)
    return model_activation.next_look(activation_id)


@task("background", recheck=60, about="FinetuningJob.project")
def follow_training_evaluations(job_id):
    if job := FinetuningJob.objects.filter(pk=job_id).first():
        finetuning_eval.tick_job_evals(job)
    return finetuning_eval.next_look(job_id)
