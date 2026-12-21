from procrastinate import RetryStrategy

from overbae.jobs import task
from overbae.services import training_agent


@task(
    "interactive",
    once=True,
    retry=RetryStrategy(max_attempts=5, wait=10),
    about="FinetuningJob.project",
)
def send_controls(job_id):
    # The list is sent whole, so a retry of an unreachable Modal repeats nothing.
    training_agent.send(job_id)


@task("background", deadline=120, about="TrainingValidationRun.job__project")
def review_check(check_id):
    training_agent.review_check(check_id)
