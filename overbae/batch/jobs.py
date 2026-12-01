"""Submit the training container to an existing AWS Batch queue.

The compute environment, not this call, chooses the machine. A job that asks
for one GPU lands on a running instance with a free GPU when one exists.
ECS pins the devices. CUDA_VISIBLE_DEVICES must not be set here.
"""

import re

from django.conf import settings

from overbae.batch.resources import training_resources
from overbae.core.aws import boto3_client


def _definition_name(image_uri: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]", "-", image_uri.rsplit("/", 1)[-1])
    return f"overmind-sft-{slug}"[:128]


def submit_training_job(
    *,
    run_id: str,
    image_uri: str,
    env: dict[str, str],
    gpu_type: str,
    gpu_count: int,
    role_arn: str,
) -> str:
    resources = training_resources(gpu_type, gpu_count)
    queue = queue_name(str(resources["instance_type"]))
    requirements = [
        {"type": "GPU", "value": str(resources["gpu"])},
        {"type": "VCPU", "value": str(resources["vcpu"])},
        {"type": "MEMORY", "value": str(resources["memory_mib"])},
    ]
    environment = [{"name": key, "value": value} for key, value in env.items() if value != ""]
    name = _definition_name(image_uri)
    registered = boto3_client("batch").register_job_definition(
        jobDefinitionName=name,
        type="container",
        platformCapabilities=["EC2"],
        containerProperties={
            "image": image_uri,
            "command": ["python", "-m", "overbae.sagemaker.sft_entrypoint"],
            "jobRoleArn": role_arn,
            "resourceRequirements": requirements,
            "environment": environment,
            "linuxParameters": {"sharedMemorySize": 8192},
        },
    )
    revision = registered["revision"]
    submitted = boto3_client("batch").submit_job(
        jobName=run_id[:128],
        jobQueue=queue,
        jobDefinition=f"{name}:{revision}",
        containerOverrides={
            "command": ["python", "-m", "overbae.sagemaker.sft_entrypoint"],
            "environment": environment,
            "resourceRequirements": requirements,
        },
    )
    return str(submitted["jobId"])


def training_status(job_id: str) -> tuple[str, str]:
    """Map a Batch status onto the SageMaker status strings the poller already handles."""
    described = boto3_client("batch").describe_jobs(jobs=[job_id])
    jobs = described.get("jobs") or []
    if not jobs:
        return "", "Batch job not found."
    status = str(jobs[0].get("status") or "")
    reason = str(jobs[0].get("statusReason") or "")
    if status == "SUCCEEDED":
        return "Completed", reason
    if status == "FAILED":
        return "Failed", reason
    if status:
        return "InProgress", reason
    return "", reason


def stop_training_job(job_id: str) -> None:
    boto3_client("batch").terminate_job(jobId=job_id, reason="cancelled")


def queue_name(instance_type: str) -> str:
    prefix = (getattr(settings, "BATCH_JOB_QUEUE_PREFIX", "") or "").strip()
    if prefix:
        return f"{prefix}-{instance_type.replace('.', '-')}"
    return getattr(settings, "BATCH_JOB_QUEUE", "")


def role_arn() -> str:
    return getattr(settings, "BATCH_JOB_ROLE_ARN", "") or getattr(
        settings, "SAGEMAKER_EXECUTION_ROLE_ARN", ""
    )
