from datetime import timedelta

import pytest
from django.utils import timezone
from job_queue import queued, run_jobs
from test_data_first_workflow import workspace

from overbae.jobs import enqueue
from overbae.models import DataExploration
from overbae.services.datasets import exploration, heartbeat
from overbae.tasks.data_exploration import explore

pytestmark = [pytest.mark.django_db, pytest.mark.covers("recovery")]


def _profile(project, dataset):
    return exploration.request(
        project,
        source_cell=dataset.active_cell,
        name="Profile",
        request_key="profile",
        kind="profile",
        sampling_request=None,
    )


def test_a_lost_job_waits_for_its_lease_restarts_and_fails_after_three_losses():
    project, _, dataset = workspace()
    op = _profile(project, dataset)
    rows = DataExploration.objects.filter(pk=op.pk)

    # Another worker still renews the lease: this look does nothing and another one follows.
    rows.update(state="running", lease_until=timezone.now() + timedelta(minutes=1))
    assert run_jobs() == 1
    assert rows.get().state == "running"
    assert queued(explore) == [{"identifier": str(op.pk)}]

    rows.update(lease_until=timezone.now() - timedelta(seconds=1))
    enqueue(explore, op.pk)
    assert run_jobs() == 1
    assert rows.get().state == "completed"
    assert queued(explore) == []

    rows.update(
        state="running",
        lease_until=timezone.now() - timedelta(seconds=1),
        attempts=heartbeat.MAX_ATTEMPTS - 1,
    )
    exploration.advance(op.pk)
    assert rows.values_list("state", "error").get() == ("failed", heartbeat.STOPPED)
