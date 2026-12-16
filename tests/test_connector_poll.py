from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import time_machine
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from factories import member_client, sync_until_live
from fakes.vendors import LangfuseAPI, Step

from collector import make_connector, make_project, stored_spans
from overbae.api.serializers import ConnectorCredentialSerializer
from overbae.models import ConnectorCredential
from overbae.services.connectors.feedforward import save_sync_config
from overbae.services.connectors.progress import checkpoint_progress, sync_progress
from overbae.services.connectors.sync import (
    boundary_import_key,
    enqueue_connector_sync,
    prepare_connector_sync,
    reset_connector_import,
    will_recarve,
)
from overbae.services.datasets import heartbeat
from overbae.services.mcp.resources import connector_resource_payload
from overbae.tasks import connector_sync

pytestmark = [pytest.mark.usefixtures("trace_collector"), pytest.mark.covers("vendor-connectors")]

_DAY_ONE = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)


@pytest.fixture
def langfuse(fake_llm, slept) -> LangfuseAPI:
    api = LangfuseAPI()
    fake_llm.network.vendors.append(api)
    return api


@pytest.fixture
def continuations(monkeypatch) -> list:
    queued: list = []
    monkeypatch.setattr(
        connector_sync.sync_connector_chunk,
        "apply_async",
        lambda *a, **k: queued.append(k.get("args", list(a))[0]),
    )
    return queued


@pytest.fixture
def credential(langfuse, continuations) -> ConnectorCredential:
    return make_connector("langfuse", base_url=langfuse.host, api_secret="sk", lookback_days=None)


def _traces(api: LangfuseAPI, count: int, *, day: int = 1, first: int = 0) -> None:
    for number in range(first, first + count):
        start = _DAY_ONE + timedelta(days=day - 1, seconds=number)
        step = Step(f"t{number}", "span", None, start=start, end=start + timedelta(seconds=1))
        api.record(uuid.uuid4().hex, [step])


def _spans(credential) -> int:
    return len(stored_spans(credential.project))


def _chunk(credential) -> dict:
    ConnectorCredential.objects.filter(id=credential.id).update(next_poll_at=None)
    return connector_sync.sync_connector_chunk(str(credential.id))


def test_backfill_imports_every_trace_once(credential, langfuse):
    _traces(langfuse, 5)

    cred = sync_until_live(credential)

    assert _spans(credential) == 5
    assert cred.backfill_imported == 5
    assert cred.sync_cursor.get("watermark") == (
        _DAY_ONE + timedelta(seconds=4)
    ).isoformat().replace("+00:00", "Z")

    _chunk(credential)
    assert _spans(credential) == 5


def test_generations_carry_a_cost_reported_or_priced(credential, langfuse):
    for second, cost in ((0, None), (1, 0.42), (2, 0.0)):
        start = _DAY_ONE + timedelta(seconds=second)
        end = start + timedelta(seconds=1)
        step = Step(
            "answer", "generation", None, tokens=(1000, 500), start=start, end=end, cost=cost
        )
        langfuse.record(uuid.uuid4().hex, [step])

    sync_until_live(credential)

    costs = sorted(span.usage["genai.cost"] for span in stored_spans(credential.project))
    # gpt-4.1-mini: 1000 in x $0.40/M + 500 out x $1.60/M
    assert costs == [0.0, pytest.approx(0.0012), 0.42]


def test_live_polling_pulls_only_what_arrived_since_the_watermark(credential, langfuse):
    _traces(langfuse, 3)
    cred = sync_until_live(credential)
    watermark_before = cred.sync_cursor["watermark"]

    _traces(langfuse, 2, first=5)
    _chunk(credential)
    credential.refresh_from_db()

    assert _spans(credential) == 5
    assert credential.sync_cursor["watermark"] > watermark_before


def test_a_trace_that_appears_after_its_poll_window_is_still_imported(credential, langfuse):
    credential = sync_until_live(credential)
    watermark = timezone.now()
    ConnectorCredential.objects.filter(pk=credential.pk).update(
        sync_cursor={"mode": "live", "watermark": watermark.isoformat()}
    )
    start = watermark - timedelta(minutes=10)
    late = Step("late", "span", None, start=start, end=start + timedelta(seconds=1))
    langfuse.record(uuid.uuid4().hex, [late])
    _chunk(credential)
    assert len([span for span in stored_spans(credential.project) if span.name == "late"]) == 1


def test_a_paged_live_poll_queues_the_next_chunk(credential, langfuse, continuations):
    _traces(langfuse, 3)
    sync_until_live(credential)
    continuations.clear()
    langfuse.page_size = 1
    _traces(langfuse, 2, first=5)

    result = _chunk(credential)
    credential.refresh_from_db()

    assert result["status"] == "live_continuing"
    assert credential.sync_status == ConnectorCredential.SyncStatus.LIVE
    assert credential.sync_cursor["next_cursor"]
    assert continuations == [str(credential.id)]


def test_an_interrupted_backfill_resumes_without_restarting_or_duplicating(langfuse, continuations):
    credential = make_connector(
        "langfuse",
        base_url=langfuse.host,
        api_secret="sk",
        lookback_days=None,
        backfill_from=_DAY_ONE,
        backfill_to=_DAY_ONE + timedelta(days=2),
    )
    _traces(langfuse, 2, day=1)
    _traces(langfuse, 3, day=2)

    _chunk(credential)
    credential.refresh_from_db()
    assert credential.sync_status == ConnectorCredential.SyncStatus.BACKFILLING
    assert _spans(credential) == 3
    assert credential.sync_cursor["windows_remaining"] >= 1

    sync_until_live(credential)
    assert _spans(credential) == 5


def test_a_vendor_outage_backs_off_and_imports_nothing(credential, langfuse):
    _traces(langfuse, 3)
    langfuse.status = 500

    _chunk(credential)
    credential.refresh_from_db()

    assert credential.sync_status == ConnectorCredential.SyncStatus.ERROR
    assert credential.sync_retry_count == 1
    assert credential.next_poll_at is not None
    assert _spans(credential) == 0


def test_the_poller_queues_only_due_active_auto_syncing_connectors(credential, continuations):
    ConnectorCredential.objects.filter(id=credential.id).update(auto_sync_enabled=True)
    later = make_connector("langfuse", project=credential.project)
    ConnectorCredential.objects.filter(id=later.id).update(
        auto_sync_enabled=True, next_poll_at=timezone.now() + timedelta(hours=1)
    )
    inactive = make_connector("langfuse", project=credential.project)
    ConnectorCredential.objects.filter(id=inactive.id).update(
        auto_sync_enabled=True, is_active=False
    )
    make_connector("langfuse", project=credential.project)

    result = connector_sync.poll_connectors()

    assert result["enqueued"] == 1
    assert continuations == [str(credential.id)]


def test_the_poller_leaves_a_running_chunk_alone_while_its_lease_lasts(
    credential, langfuse, continuations, monkeypatch
):
    _traces(langfuse, 1)
    ConnectorCredential.objects.filter(id=credential.id).update(auto_sync_enabled=True)
    langfuse.status = 429
    still_running = timedelta(seconds=heartbeat.STALE_SECONDS - 60)
    polled: list[int] = []

    def vendor_backoff(_seconds):
        if polled:
            return
        langfuse.status = 200
        with time_machine.travel(timezone.now() + still_running):
            polled.append(connector_sync.poll_connectors()["enqueued"])

    monkeypatch.setattr(time, "sleep", vendor_backoff)
    _chunk(credential)

    assert polled == [0]
    assert _spans(credential) == 1


def test_a_manual_sync_runs_with_auto_sync_off(credential, langfuse):
    _traces(langfuse, 3)
    assert credential.auto_sync_enabled is False

    cred = sync_until_live(credential)

    assert cred.sync_status == ConnectorCredential.SyncStatus.LIVE
    assert _spans(credential) == 3


def test_imported_spans_are_visible_to_the_collector_without_fabricated_scores(
    credential, langfuse
):
    from overbae.services.otel_collector import list_trace_scores

    _traces(langfuse, 3)
    sync_until_live(credential)
    landed = stored_spans(credential.project)
    assert len(landed) == 3
    assert all(not list_trace_scores(credential.project_id, span.trace_id) for span in landed)


def test_a_sync_request_restarts_a_backfill_that_imported_nothing(credential):
    ConnectorCredential.objects.filter(pk=credential.pk).update(
        sync_status=ConnectorCredential.SyncStatus.LIVE,
        sync_cursor={"mode": "live", "watermark": None},
        total_traces_imported=0,
    )
    credential.refresh_from_db()
    enqueue_connector_sync(credential)
    credential.refresh_from_db()
    assert credential.sync_status == ConnectorCredential.SyncStatus.BACKFILLING
    assert credential.sync_cursor == {}


def test_a_sync_request_keeps_the_live_cursor_after_an_import(credential):
    cursor = {"mode": "live", "watermark": "2026-01-01T00:00:00Z"}
    ConnectorCredential.objects.filter(pk=credential.pk).update(
        sync_status=ConnectorCredential.SyncStatus.LIVE,
        sync_cursor=cursor,
        total_traces_imported=4,
    )
    credential.refresh_from_db()
    enqueue_connector_sync(credential)
    credential.refresh_from_db()
    assert credential.sync_status == ConnectorCredential.SyncStatus.LIVE
    assert credential.sync_cursor == cursor


def test_a_sync_request_restarts_the_backfill_when_the_boundaries_changed(credential):
    ConnectorCredential.objects.filter(pk=credential.pk).update(
        sync_status=ConnectorCredential.SyncStatus.LIVE,
        sync_cursor={"mode": "live", "watermark": "2026-01-01T00:00:00Z"},
        total_traces_imported=4,
        capability_mapping={"source": "observation_name", "names": ["analyze_email"]},
        imported_boundary_key=boundary_import_key(
            {"source": "observation_name", "names": ["run_invoice_agent"]}
        ),
    )
    credential.refresh_from_db()
    enqueue_connector_sync(credential)
    credential.refresh_from_db()
    assert credential.sync_status == ConnectorCredential.SyncStatus.BACKFILLING
    assert credential.sync_cursor == {}


def test_saving_settings_in_the_console_keeps_imported_traces(credential, langfuse):
    _traces(langfuse, 2)
    sync_until_live(credential)

    response = member_client(credential.project).post(
        reverse("connectorcredential-config", args=[credential.id]),
        {"lookback_days": 7},
        format="json",
    )

    assert response.status_code == 201
    credential.refresh_from_db()
    assert _spans(credential) == 2
    assert credential.sync_cursor == {}


def test_switching_the_source_project_replaces_its_imported_traces(credential, langfuse):
    _traces(langfuse, 2)
    sync_until_live(credential)
    langfuse.traces.clear()
    _traces(langfuse, 1, first=10)

    member_client(credential.project).post(
        reverse("connectorcredential-config", args=[credential.id]),
        {"source_project_id": "another-project"},
        format="json",
    )
    sync_until_live(credential)

    assert _spans(credential) == 1


def test_a_source_change_saved_during_a_recarve_still_recarves(credential, langfuse):
    _traces(langfuse, 1)
    sync_until_live(credential)
    save_sync_config(credential, source_project_id="second")
    credential.refresh_from_db()
    save_sync_config(credential, source_project_id="third")

    prepare_connector_sync(credential)

    credential.refresh_from_db()
    assert will_recarve(credential)


def test_split_trace_pages_and_retries_do_not_inflate_import_counts(credential, langfuse):
    start = _DAY_ONE
    root = Step("root", "span", None, start=start, end=start + timedelta(seconds=2))
    child = Step(
        "child",
        "span",
        root.id,
        start=start + timedelta(seconds=1),
        end=start + timedelta(seconds=2),
    )
    langfuse.record(uuid.uuid4().hex, [root, child])
    langfuse.page_size = 1
    cred = sync_until_live(credential)
    assert cred.total_traces_imported == 1
    assert cred.total_spans_imported == 2
    _chunk(credential)
    credential.refresh_from_db()
    assert credential.total_traces_imported == 1
    assert credential.total_spans_imported == 2


def test_all_history_clears_the_previous_lookback(credential):
    save_sync_config(credential, lookback_days=1)
    assert save_sync_config(credential).lookback_days == 1
    assert save_sync_config(credential, lookback_days=None).lookback_days is None


def test_manual_import_resumes_after_provider_throttling(credential, langfuse, continuations):
    langfuse.status = 429
    result = _chunk(credential)
    assert result["status"] == "error"
    assert continuations == [str(credential.id)]
    credential.refresh_from_db()
    assert credential.auto_sync_enabled is False


def test_source_count_and_eta_include_waits_and_survive_page_resume(
    credential, langfuse, time_machine
):
    clock = time_machine
    clock.move_to(_DAY_ONE + timedelta(days=2), tick=False)
    _traces(langfuse, 6)
    langfuse.page_size = 2
    _chunk(credential)
    credential.refresh_from_db()
    first = sync_progress(credential)
    assert first.total_estimate == 6
    assert first.observations_total == 6
    assert first.imported == 2
    clock.shift(60)
    _chunk(credential)
    credential.refresh_from_db()
    progress = sync_progress(credential)
    assert progress.imported == 4
    assert progress.estimated_seconds_remaining == 30
    assert len([call for call in langfuse.requests if "/v2/metrics" in call.url]) == 1
    # Status polling never calls the provider and doesn't count lease expiry as a retry.
    assert progress.retry_at is None
    clock.shift(301)
    assert sync_progress(credential).estimated_seconds_remaining is None
    assert sync_progress(credential).state == "waiting"
    _chunk(credential)
    credential.refresh_from_db()
    progress = sync_progress(credential)
    assert progress.state == "complete"
    assert progress.imported == 6
    assert progress.estimated_seconds_remaining == 0


def test_source_count_persists_when_a_data_page_is_throttled(credential, langfuse):
    _traces(langfuse, 3)
    langfuse.page_size = 1
    _chunk(credential)
    credential.refresh_from_db()
    total = sync_progress(credential).total_estimate
    langfuse.status = 429
    _chunk(credential)
    credential.refresh_from_db()
    progress = sync_progress(credential)
    assert progress.total_estimate == total == 3
    assert progress.imported == 1
    assert progress.state == "waiting"
    assert progress.estimated_seconds_remaining is None
    assert progress.retry_at is not None


def test_unavailable_count_does_not_block_import_and_is_retried(credential, langfuse, time_machine):
    time_machine.move_to(_DAY_ONE + timedelta(days=2), tick=False)
    _traces(langfuse, 4)
    langfuse.page_size = 1
    langfuse.metrics_status = 429
    _chunk(credential)
    credential.refresh_from_db()
    assert sync_progress(credential).total_estimate is None
    assert sync_progress(credential).imported == 1
    time_machine.shift(301)
    langfuse.metrics_status = 200
    _chunk(credential)
    credential.refresh_from_db()
    progress = ConnectorCredentialSerializer(credential).data["sync_progress"]
    assert progress["total_estimate"] == 4
    assert progress["imported"] == 2
    assert progress["estimated_seconds_remaining"] == 301
    resource = connector_resource_payload(
        credential.project, credential, "overmind://connectors/test"
    )
    assert resource["sync"]["progress"] == progress


def test_empty_backfill_reports_completion_instead_of_estimating(credential, langfuse):
    _chunk(credential)
    credential.refresh_from_db()
    progress = sync_progress(credential)
    assert credential.sync_status == "live"
    assert progress.state == "complete"
    assert progress.imported == 0
    assert progress.estimated_seconds_remaining == 0


def test_metrics_quota_wait_does_not_block_trace_pages_or_retry_early(
    credential, langfuse, time_machine
):
    time_machine.move_to(_DAY_ONE + timedelta(days=2), tick=False)
    _traces(langfuse, 4)
    langfuse.page_size = 1
    langfuse.metrics_status = 429
    langfuse.metrics_retry_after = 3600
    _chunk(credential)
    time_machine.shift(301)
    _chunk(credential)
    assert len([call for call in langfuse.requests if "/v2/metrics" in call.url]) == 1
    assert _spans(credential) == 2


def test_totals_and_progress_count_the_target_project(credential, langfuse):
    target = make_project()
    save_sync_config(credential, target_project=target)
    _traces(langfuse, 3)
    credential = sync_until_live(credential)
    assert len(stored_spans(target)) == 3
    assert (credential.total_spans_imported, credential.total_traces_imported) == (3, 3)
    assert sync_progress(credential).imported == 3


def test_a_failed_live_poll_after_a_finished_backfill_is_not_complete(credential, langfuse):
    _traces(langfuse, 1)
    credential = sync_until_live(credential)
    assert sync_progress(credential).state == "complete"
    retry = timezone.now() + timedelta(minutes=5)
    ConnectorCredential.objects.filter(pk=credential.pk).update(
        sync_error="Langfuse rate limited", next_poll_at=retry
    )
    credential.refresh_from_db()
    progress = sync_progress(credential)
    assert progress.state == "waiting"
    assert progress.retry_at == retry
    assert progress.estimated_seconds_remaining is None


def test_a_middle_chunk_does_not_count_the_whole_import(credential, langfuse):
    _traces(langfuse, 3)
    langfuse.page_size = 1
    _chunk(credential)
    with CaptureQueriesContext(connection) as queries:
        _chunk(credential)
    credential.refresh_from_db()
    assert credential.total_traces_imported == 2
    assert not [q["sql"] for q in queries if "COUNT(" in q["sql"] and "resource_attrs" in q["sql"]]


def test_a_reset_reaches_spans_in_a_former_target_project(credential, langfuse):
    first, second = make_project(), make_project()
    save_sync_config(credential, target_project=first)
    _traces(langfuse, 2)
    sync_until_live(credential)
    assert len(stored_spans(first)) == 2
    save_sync_config(credential, target_project=second)
    assert reset_connector_import(credential) == 2
    assert not stored_spans(first)


def test_a_chunk_without_new_traces_keeps_the_import_active(credential, langfuse):
    _traces(langfuse, 3)
    langfuse.page_size = 1
    _chunk(credential)
    credential.refresh_from_db()
    with time_machine.travel(timezone.now() + timedelta(minutes=10), tick=False):
        checkpoint_progress(credential, credential.sync_cursor["progress"], gained=0, done=False)
        assert sync_progress(credential).state != "waiting"


def test_the_poller_resumes_a_backfill_whose_worker_died_with_auto_sync_off(
    credential, continuations
):
    ConnectorCredential.objects.filter(id=credential.id).update(
        sync_status=ConnectorCredential.SyncStatus.BACKFILLING,
        next_poll_at=timezone.now() - timedelta(minutes=1),
    )

    assert connector_sync.poll_connectors()["enqueued"] == 1
    assert continuations == [str(credential.id)]


def test_saving_the_same_settings_again_keeps_the_running_import(credential):
    cursor = {"mode": "live", "watermark": "2026-01-01T00:00:00Z"}
    ConnectorCredential.objects.filter(pk=credential.pk).update(sync_cursor=cursor)
    active = credential.active_config()

    saved = save_sync_config(credential, lookback_days=active.lookback_days)

    credential.refresh_from_db()
    assert saved.pk == active.pk
    assert credential.sync_cursor == cursor


@pytest.mark.parametrize("state", ["draft", "disconnected"])
def test_a_sync_of_an_unconfigured_or_disconnected_connector_is_refused(credential, state):
    if state == "draft":
        credential.configs.all().delete()
    else:
        ConnectorCredential.objects.filter(pk=credential.pk).update(is_active=False)

    response = member_client(credential.project).post(
        reverse("connectorcredential-sync", args=[credential.id])
    )

    assert response.status_code == 400
    credential.refresh_from_db()
    assert credential.sync_status != ConnectorCredential.SyncStatus.BACKFILLING


@pytest.mark.covers("tenancy")
def test_a_member_cannot_sync_config_or_remap_into_a_project_they_cannot_reach(credential):
    from overbae.models import ConnectorSyncConfig

    elsewhere = make_project()
    ConnectorSyncConfig.objects.filter(credential=credential).update(target_project=elsewhere)
    client = member_client(credential.project)

    for name, body in (
        ("connectorcredential-sync", None),
        ("connectorcredential-config", {"lookback_days": 9}),
    ):
        assert (
            client.post(reverse(name, args=[credential.id]), body, format="json").status_code == 403
        )
    remap = client.put(
        reverse("connectorcredential-capability-mapping", args=[credential.id]),
        {"source": "trace_name", "names": ["x"]},
        format="json",
    )
    assert remap.status_code == 403
    # New credentials start a sync into every target, so they need the same reach.
    rotate = client.patch(
        reverse("connectorcredential-detail", args=[credential.id]),
        {"api_key": "pk-new", "api_secret": "sk-new"},
        format="json",
    )
    assert rotate.status_code == 403
    assert credential.configs.count() == 1


@pytest.mark.covers("tenancy")
def test_a_stored_secret_is_not_sent_to_a_new_host_or_vendor(credential):
    client = member_client(credential.project)
    url = reverse("connectorcredential-detail", args=[credential.id])

    moved = client.patch(url, {"base_url": "https://collector.example"}, format="json")
    switched = client.patch(url, {"connector_type": "langsmith"}, format="json")

    assert (moved.status_code, switched.status_code) == (400, 400)
    credential.refresh_from_db()
    assert (credential.base_url, credential.connector_type) != (
        "https://collector.example",
        "langsmith",
    )


def test_lookback_days_out_of_range_or_not_a_number_is_refused(credential):
    client = member_client(credential.project)
    config = client.post(
        reverse("connectorcredential-config", args=[credential.id]),
        {"lookback_days": 10**12},
        format="json",
    )
    discover = client.get(
        f"/api/connector-credentials/{credential.id}/discover-capabilities/",
        {"lookback_days": "a week"},
    )
    assert (config.status_code, discover.status_code) == (400, 400)


def test_a_mapping_to_a_capability_the_project_does_not_have_is_refused(credential):
    response = member_client(credential.project).put(
        reverse("connectorcredential-capability-mapping", args=[credential.id]),
        {"source": "trace_name", "names": ["x"], "assignments": {"x": "No Such Capability"}},
        format="json",
    )
    assert response.status_code == 400
    credential.refresh_from_db()
    assert credential.capability_mapping == {}


def requested_import(credential, *, pages=100):
    from overbae.services.connectors import imports

    return imports.request(
        credential.project, connector_id=credential.pk, request_key="retained-page", max_pages=pages
    )


@pytest.mark.parametrize("recovery", ["resume", "cancel"])
def test_requested_import_recovers_published_page_after_database_rollback(
    credential, langfuse, recovery
):
    from overbae.models import ConnectorSyncRun
    from overbae.services.connectors import imports

    _traces(langfuse, 3)
    run = requested_import(credential)

    class WorkerExit(BaseException):
        pass

    def crash_after_ingestion(execute, sql, params, many, context):
        if sql.startswith('UPDATE "overbae_connectorsyncrun"') and stored_spans(credential.project):
            raise WorkerExit()
        return execute(sql, params, many, context)

    with pytest.raises(WorkerExit), connection.execute_wrapper(crash_after_ingestion):
        connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    assert run.result["pages"] == 0 and run.result["publication"]["sha256"]
    assert run.spans_created == 0 and len(stored_spans(credential.project)) == 3
    assert run.result["counts_status"] == "pending_readback"
    provider_calls = len(langfuse.requests)
    if recovery == "resume":
        ConnectorSyncRun.objects.filter(pk=run.pk).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
        connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    else:
        imports.cancel(run)
    run.refresh_from_db()
    assert len(langfuse.requests) == provider_calls
    assert run.status == ("completed" if recovery == "resume" else "cancelled")
    assert run.spans_created == 3 and run.traces_seen == 3
    connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    assert run.spans_created == 3
    assert imports.retained_fingerprint(run) == run.request["source_fingerprint"]


def test_requested_import_live_claim_and_cancel_never_fetch(credential, langfuse):
    from overbae.services.connectors import imports

    run = requested_import(credential)
    run.status, run.attempt, run.lease_until = "running", uuid.uuid4(), heartbeat.lease_end()
    run.save()
    connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    assert not langfuse.requests
    imports.cancel(run)
    connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    assert run.status == "cancelled" and not langfuse.requests


def test_requested_import_rechecks_changed_credentials_before_fetch(credential, langfuse):
    run = requested_import(credential)
    credential.api_key = "different-provider-project-key"
    credential.save(update_fields=["api_key"])
    connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    assert run.status == "failed" and not langfuse.requests
    assert run.traces_seen == run.spans_created == 0


def test_requested_import_rejects_trace_overflow_before_publication(credential, langfuse):
    _traces(langfuse, 1)
    run = requested_import(credential)
    run.result["trace_ids"] = [uuid.uuid4().hex for _ in range(10000)]
    run.save(update_fields=["result"])
    connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    assert run.status == "failed" and not stored_spans(credential.project)
    assert run.spans_created == 0 and run.result["pages"] == 0


def test_requested_import_recovery_redelivers_same_run(
    credential, continuations, django_capture_on_commit_callbacks
):
    from overbae.services.connectors import imports

    with django_capture_on_commit_callbacks(execute=True):
        run = requested_import(credential)
        retry = requested_import(credential)
        imports.recover(run)
    assert retry.pk == run.pk and credential.runs.count() == 1
    assert continuations == [str(credential.pk)] * 3


def test_adapter_uses_its_config_snapshot_after_a_new_version(credential, langfuse):
    from overbae.models import ConnectorSyncConfig
    from overbae.services.connectors import get_adapter

    config = credential.active_config()
    config.backfill_from, config.backfill_to = _DAY_ONE, _DAY_ONE + timedelta(days=1)
    config.save(update_fields=["backfill_from", "backfill_to"])
    _traces(langfuse, 1)
    adapter = get_adapter(credential, config=config)
    ConnectorSyncConfig.objects.create(
        credential=credential,
        version=2,
        effective_from=timezone.now(),
        backfill_from=_DAY_ONE + timedelta(days=5),
        backfill_to=_DAY_ONE + timedelta(days=6),
    )
    page = adapter.fetch_page({"mode": "backfill", "import_run": True})
    assert page.units
    assert page.window_from == _DAY_ONE and page.window_to == _DAY_ONE + timedelta(days=1)


@pytest.mark.parametrize("missing_file", [False, True])
def test_cancelled_import_fences_prepared_and_delayed_publication(
    credential, langfuse, missing_file
):
    import base64

    from django.core.files.storage import default_storage

    from overbae.services import otel_collector
    from overbae.services.connectors import imports

    _traces(langfuse, 2)
    run = requested_import(credential)
    locks = 0

    class WorkerExit(BaseException):
        pass

    def crash_before_publication(execute, sql, params, many, context):
        nonlocal locks
        if "FOR UPDATE" in sql and "overbae_connectorsyncrun" in sql:
            locks += 1
            if locks == 4:
                raise WorkerExit()
        return execute(sql, params, many, context)

    with pytest.raises(WorkerExit), connection.execute_wrapper(crash_before_publication):
        connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    publication = run.result["publication"]
    payload = imports.page_bytes(run)
    assert not stored_spans(credential.project)
    if missing_file:
        default_storage.delete(publication["file"])
    imports.cancel(run)
    run.refresh_from_db()
    assert run.status == "cancelled" and run.result["counts_status"] == "observed"
    assert run.spans_created == run.traces_seen == 0
    receipt = otel_collector.publish_trace_import(
        credential.project_id,
        request_key=publication["request_key"],
        fingerprint=publication["fingerprint"],
        otlp_json=base64.b64decode(payload["otlp_json"]),
    )
    assert receipt["state"] == "cancelled" and not stored_spans(credential.project)


@pytest.mark.parametrize("fault", ["before", "after", "malformed", "missing_traces", "overflow"])
@pytest.mark.parametrize("recovery", ["resume", "cancel"])
def test_requested_import_reconciles_uncertain_http_acknowledgements(
    credential, langfuse, settings, scripted, fault, recovery
):
    import httpx

    from overbae.services.connectors import imports

    _traces(langfuse, 2)
    upstream = settings.OTEL_URL
    settings.OTEL_URL = "https://collector-ack.test"
    failed = True

    def forward(call):
        publication = call.path.endswith("/PublishTraceImport")
        if publication and failed and fault == "before":
            raise httpx.ReadTimeout("Reply unavailable")
        response = httpx.post(upstream + call.path, content=call.body, headers=call.headers)
        if publication and failed:
            if fault == "after":
                raise httpx.ReadTimeout("Reply lost after commit")
            if fault in {"missing_traces", "overflow"}:
                receipt = response.json()
                if fault == "missing_traces":
                    receipt["traceIds"] = []
                else:
                    receipt["observedSpans"] = str(2**63)
                return (
                    200,
                    {"content-type": "application/json"},
                    httpx.Response(200, json=receipt).content,
                )
            return 200, {"content-type": "application/json"}, b'{"state":"published"}'
        return response.status_code, {"content-type": "application/json"}, response.content

    proxy = scripted(settings.OTEL_URL).then(forward)
    run = requested_import(credential)
    connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    assert run.status == "running" and run.spans_created == 0
    assert run.result["counts_status"] == "pending_readback"
    retained = dict(run.result["publication"])
    vendor_calls = len(langfuse.requests)
    failed = False
    if recovery == "cancel":
        imports.cancel(run)
    else:
        connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    assert run.status == ("completed" if recovery == "resume" else "cancelled")
    assert run.spans_created == (0 if recovery == "cancel" and fault == "before" else 2)
    assert len(langfuse.requests) == vendor_calls
    publications = [call for call in proxy.calls if call.path.endswith("/PublishTraceImport")]
    assert publications
    assert all(call.json["requestKey"] == retained["request_key"] for call in publications)
    assert all(call.json["fingerprint"] == retained["fingerprint"] for call in publications)


def test_requested_import_retains_scalar_capability_mapping(credential, langfuse):
    from factories import make_capability

    capability = make_capability(credential.project, "Imported operation")
    credential.capability_mapping = {
        "source": "observation_name",
        "names": ["t0"],
        "assignments": {"t0": str(capability.pk)},
    }
    credential.save(update_fields=["capability_mapping"])
    _traces(langfuse, 1)
    run = requested_import(credential)
    connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    assert run.status == "completed", run.error
    assert run.spans_created == 1
    assert stored_spans(credential.project)[0].attributes["overmind.capability.id"] == str(
        capability.pk
    )


@pytest.mark.parametrize("recovery", ["cancel", "resume"])
def test_legacy_unacknowledged_page_is_not_reissued_or_reported_as_cancelled(
    credential, langfuse, recovery
):
    from overbae.services.connectors import imports

    run = requested_import(credential)
    run.result["publication"] = {"file": "legacy-page.json", "dispatched": True}
    run.save(update_fields=["result"])
    if recovery == "cancel":
        imports.cancel(run)
    else:
        connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    assert run.status == "failed" and run.result["counts_status"] == "unavailable"
    assert not langfuse.requests and not stored_spans(credential.project)


@pytest.mark.parametrize("status", [400, 401, 403, 409, 503])
def test_import_cancellation_distinguishes_rejection_from_unknown_acknowledgement(
    credential, langfuse, settings, scripted, status
):
    import httpx

    from overbae.services.connectors import imports

    _traces(langfuse, 1)
    upstream = settings.OTEL_URL
    settings.OTEL_URL = "https://collector-cancel.test"
    cancelling, restored = False, False

    def forward(call):
        if call.path.endswith("/PublishTraceImport") and not restored:
            if cancelling:
                return status, {}, b"{}"
            raise httpx.ReadTimeout("Publication acknowledgement unavailable")
        response = httpx.post(upstream + call.path, content=call.body, headers=call.headers)
        return response.status_code, {"content-type": "application/json"}, response.content

    proxy = scripted(settings.OTEL_URL).then(forward)
    run = requested_import(credential)
    connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
    run.refresh_from_db()
    assert run.result["publication"] and run.status == "running"
    cancelling = True
    imports.cancel(run)
    run.refresh_from_db()
    assert str(status) in run.error
    if status == 503:
        assert run.status == "running" and run.result["counts_status"] == "pending_readback"
        restored = True
        connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
        run.refresh_from_db()
        assert run.status == "cancelled" and run.result["counts_status"] == "observed"
    else:
        assert run.status == "failed" and run.result["counts_status"] == "unavailable"
        calls = len(proxy.calls)
        connector_sync.sync_connector_chunk(str(credential.pk), str(run.pk))
        assert len(proxy.calls) == calls
    assert not stored_spans(credential.project)
