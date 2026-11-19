from overbae.core.errors import InputValidationError


def published_run_reference(job):
    if not job.remote_job_id.startswith("training:"):
        return job.remote_job_id
    execution = job.executions.filter(
        pk=job.remote_job_id.split(":", 1)[1], state="succeeded"
    ).first()
    if execution is None:
        raise InputValidationError("The native training execution has no published checkpoint")
    receipt = execution.submission.get("published_artifact", {})
    identity = receipt.get("artifact_identity")
    run_id = execution.submission.get("run_id")
    if not run_id or not identity or identity != job.result.get("artifact_identity"):
        raise InputValidationError("The published checkpoint identity does not match this job")
    return run_id
