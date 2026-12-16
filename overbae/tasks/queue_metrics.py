"""Publish the work that waits and runs, for the operator alarms."""

import logging

import boto3
import botocore.session
from botocore.config import Config
from botocore.credentials import ContainerProvider, CredentialResolver
from django.conf import settings

from overbae.services.queue_capacity import (
    NAMESPACE,
    metric_data,
    read_workloads,
)

logger = logging.getLogger(__name__)


def publish():
    if not settings.QUEUE_METRICS_ENABLED:
        return {"enabled": False}
    cluster = settings.QUEUE_METRICS_CLUSTER
    if not cluster:
        raise ValueError("QUEUE_METRICS_CLUSTER is required when queue metrics are enabled")
    # The SDK's own limits bound this step of the clock job. Failed samples stay missing,
    # which trips the monitor-health alarm rather than reporting a healthy zero.
    config = Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 1})
    # Archive credentials are also present in the worker environment. Monitoring
    # must use its ECS role, with credential rotation retained by ContainerProvider.
    role_session = botocore.session.get_session()
    role_session.register_component(
        "credential_provider", CredentialResolver([ContainerProvider()])
    )
    session = boto3.Session(botocore_session=role_session)
    if session.get_credentials() is None:
        raise RuntimeError("Queue metrics require an ECS task role")
    points = metric_data(read_workloads(), cluster=cluster)
    cloudwatch = session.client("cloudwatch", region_name=settings.AWS_REGION, config=config)
    cloudwatch.put_metric_data(Namespace=NAMESPACE, MetricData=points)
    logger.info("queue_capacity: published %s metrics for %s", len(points), cluster)
    return {"metrics": len(points)}
