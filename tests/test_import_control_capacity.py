"""Control work must stay proportional to live imports, not retained history."""

import json
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from factories import make_project

from overbae.models import Dataset, DatasetImport
from overbae.services.datasets import admission
from overbae.services.queue_capacity import read_workloads

pytestmark = [pytest.mark.django_db, pytest.mark.covers("capacity")]


def examined_import_rows(node):
    examined = 0
    if node.get("Relation Name") == "overbae_datasetimport":
        examined = (
            node.get("Actual Rows", 0)
            + node.get("Rows Removed by Filter", 0)
            + node.get("Rows Removed by Index Recheck", 0)
        ) * node.get("Actual Loops", 1)
    return examined + sum(examined_import_rows(child) for child in node.get("Plans", []))


def test_metrics_and_admission_do_not_walk_finished_imports():
    now = timezone.now()
    old = now - timedelta(days=30)
    project = make_project()

    def add(state, **fields):
        return DatasetImport(
            project=project,
            dataset=Dataset(project=project, name=state, state="landing"),
            state=state,
            **{"queued_at": now, **fields},
        )

    ended = {"queued_at": old, "admitted_at": old, "finished_at": old}
    rows = [
        add("queued"),
        add("running", lease_until=now + timedelta(minutes=60)),
        add("blocked", failure_code="worker_timeout", finished_at=now),
        *(
            add(state, failure_code="worker_timeout" if state == "blocked" else "", **ended)
            for state in ("complete", "blocked")
            for _ in range(4000)
        ),
    ]
    Dataset.objects.bulk_create([row.dataset for row in rows], batch_size=500)
    DatasetImport.objects.bulk_create(rows, batch_size=500)
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE overbae_dataset")
        cursor.execute("ANALYZE overbae_datasetimport")
    with CaptureQueriesContext(connection) as captured:
        workload = read_workloads()["landing"]
        admission.reconcile()
    assert (workload["waiting"], workload["running"], workload["blocked"]) == (1, 1, 1)
    queries = [
        item["sql"]
        for item in captured
        if "overbae_datasetimport" in item["sql"] and item["sql"].startswith(("SELECT", "UPDATE"))
    ]
    assert len(queries) >= 4
    for query in queries:
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + query)
            [explained] = cursor.fetchone()[0]
        assert examined_import_rows(explained["Plan"]) < 100, json.dumps(explained, indent=2)
