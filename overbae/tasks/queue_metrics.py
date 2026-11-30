"""Publish queue health independently of the workers whose backlog it measures."""

import logging
from datetime import timedelta

import boto3
import botocore.session
from botocore.config import Config
from botocore.credentials import ContainerProvider, CredentialResolver
from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from overbae.services import research_metrics
from overbae.services.queue_capacity import (
    NAMESPACE,
    WORKER_SERVICES,
    metric_data,
    read_workloads,
)

logger = logging.getLogger(__name__)


@shared_task(name="overbae.tasks.queue_metrics.publish", ignore_result=True)
def publish():
    if not settings.QUEUE_METRICS_ENABLED:
        return {"enabled": False}
    cluster = settings.QUEUE_METRICS_CLUSTER
    if not cluster:
        raise ValueError("QUEUE_METRICS_CLUSTER is required when queue metrics are enabled")
    # The control pool is threaded; bound SDK I/O itself instead of declaring a
    # Celery time limit that threads cannot enforce. Failed samples stay missing,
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
    ecs = session.client("ecs", region_name=settings.AWS_REGION, config=config)
    services = ecs.describe_services(cluster=cluster, services=list(WORKER_SERVICES.values()))
    counts = {
        service["serviceName"]: service.get("runningCount", 0)
        for service in services.get("services", [])
    }
    running = {queue: counts.get(service, 0) for queue, service in WORKER_SERVICES.items()}
    cache.set("queue-capacity:landing:workers", running.get("landing", 0), timeout=90)
    points = metric_data(read_workloads(), running, cluster=cluster)
    cloudwatch = session.client("cloudwatch", region_name=settings.AWS_REGION, config=config)
    cloudwatch.put_metric_data(Namespace=NAMESPACE, MetricData=points)
    logger.info("queue_capacity: published %s metrics for %s", len(points), cluster)
    # Requests that reached Run since the last publication; alarms on these live with the
    # queue alarms, outside this repository.
    through = timezone.now()
    after = cache.get("research-metrics:through") or through - timedelta(seconds=60)
    requests = research_metrics.metric_data(
        research_metrics.reached_run(after, through), cluster=cluster
    )
    if requests:
        cloudwatch.put_metric_data(Namespace=research_metrics.NAMESPACE, MetricData=requests)
    cache.set("research-metrics:through", through, timeout=3600)
    return {"metrics": len(points)}
