from overbae.jobs import task
from overbae.models import DataPartitionPlan
from overbae.services.datasets import heartbeat, partition_plans


@task(
    "compute-batch",
    deadline=1200,
    recheck=heartbeat.STALE_SECONDS,
    about="DataPartitionPlan.project",
)
def build_plan(plan_id):
    partition_plans.build(plan_id)
    return heartbeat.next_look(DataPartitionPlan.objects, plan_id)
