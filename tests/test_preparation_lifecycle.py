from datetime import timedelta

import pytest
from django.utils import timezone
from mcp_fixtures import mcp_context

from overbae.models import Activity, Dataset, DatasetPreparation
from overbae.services.datasets import preparation_workflow
from overbae.tasks.datasets import reap_stuck_runs

pytestmark = [pytest.mark.django_db, pytest.mark.covers("recovery")]


def test_cancelled_and_idle_preparations_end_while_recent_activity_keeps_work_open():
    context = mcp_context(permission=["read", "write"], client_name="codex")
    datasets = [
        Dataset.objects.create(project=context.project, name=name)
        for name in ("Cancelled", "Idle", "Active")
    ]
    opened = [
        preparation_workflow.start(dataset, context, f"open-{dataset.pk}") for dataset in datasets
    ]
    preparation_workflow.end(datasets[0])
    opened[0].refresh_from_db()
    assert opened[0].state == "cancelled"
    stale = timezone.now() - timedelta(hours=25)
    DatasetPreparation.objects.filter(pk__in=[row.pk for row in opened[1:]]).update(
        updated_at=stale
    )
    Activity.objects.filter(key=f"preparation:{opened[1].pk}").update(updated_at=stale)
    assert reap_stuck_runs()["preparations_expired"] == 1
    for row in opened[1:]:
        row.refresh_from_db()
    assert opened[1].state == "cancelled"
    assert opened[2].state == "preparing"
    restarted = preparation_workflow.start(datasets[1], context, "after-expiry")
    assert restarted.state == "preparing"
    assert restarted.pk != opened[1].pk
