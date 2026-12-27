from procrastinate import RetryStrategy

from overbae.jobs import task
from overbae.services import model_lifecycle


@task("background", retry=RetryStrategy(max_attempts=5, exponential_wait=5))
def forget_training(job_id, user_id, removals):
    """Remove a deleted training job's files from Modal and S3. Repeating it is safe."""
    model_lifecycle.forget_files(job_id, user_id, removals)
