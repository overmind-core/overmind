"""Jobs that pull traces via connector adapters and store them as Spans."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from datetime import timedelta
from itertools import batched
from math import ceil
from typing import Any

from django.db.models import Q
from django.utils import timezone
from procrastinate import RetryStrategy

from overbae.jobs import DeadlineExceededError, task, until
from overbae.services.connectors.capabilities import relabel_connector_capabilities
from overbae.services.connectors.progress import checkpoint_progress
from overbae.services.connectors.sync import count_imported
from overbae.services.datasets import heartbeat
from overbae.services.otel_collector import ingest_spans

logger = logging.getLogger(__name__)

_BACKOFF_BASE_SECONDS = 30
# Generous enough that a user reading docs mid-setup never loses their draft.
_DRAFT_TTL = timedelta(hours=24)
_BACKOFF_CAP_SECONDS = 3600
_MAX_SYNC_RETRIES = 12
_CHUNK_DEADLINE = 60 * 18


def upsert_spans(project, span_dicts: Iterable[dict[str, Any]]) -> Iterator[int]:
    """Store imported spans; yields how many are new after each export, so that a failure keeps
    the count of what is stored. The collector keeps the span it has unless the incoming one has
    a higher ``connector.version`` or repairs an incomplete ancestry."""
    # Every export is one durable transaction in the collector, so a small one costs as much.
    for batch in batched(span_dicts, 500, strict=False):
        yield ingest_spans(project.id, batch)


def _save_sync_state(credential, **fields) -> None:
    from overbae.models import ConnectorCredential

    ConnectorCredential.objects.filter(pk=credential.pk).update(**fields)
    for key, value in fields.items():
        setattr(credential, key, value)


def _apply_backoff(credential, exc: Exception) -> dict:
    from overbae.models import ConnectorCredential

    retry = credential.sync_retry_count + 1
    status_code = getattr(exc, "status_code", None) or getattr(
        getattr(exc, "response", None), "status_code", None
    )
    auth_failure = status_code in (401, 403)

    if status_code == 429:
        delay = ceil(getattr(exc, "retry_after", None) or _BACKOFF_BASE_SECONDS)
        _save_sync_state(
            credential,
            sync_status=ConnectorCredential.SyncStatus.ERROR,
            sync_error=str(exc)[:1000],
            next_poll_at=timezone.now() + timedelta(seconds=delay),
        )
        return {"status": "error", "retry_after": delay, "error": str(exc)}

    if auth_failure or retry >= _MAX_SYNC_RETRIES:
        prefix = (
            "Authentication failed — update the credentials, then re-enable auto-sync. "
            if auth_failure
            else "Automatic sync paused after repeated failures — re-enable auto-sync to retry. "
        )
        _save_sync_state(
            credential,
            sync_status=ConnectorCredential.SyncStatus.ERROR,
            sync_error=(prefix + str(exc))[:1000],
            sync_retry_count=retry,
            auto_sync_enabled=False,
            next_poll_at=None,
        )
        logger.warning(
            "connector poll: %s (%s) disabled after %d failures: %s",
            credential.name,
            credential.connector_type,
            retry,
            exc,
        )
        return {"status": "disabled", "error": str(exc)}

    delay = min(_BACKOFF_CAP_SECONDS, _BACKOFF_BASE_SECONDS * (2 ** (retry - 1)))
    _save_sync_state(
        credential,
        sync_status=ConnectorCredential.SyncStatus.ERROR,
        sync_error=str(exc)[:1000],
        sync_retry_count=retry,
        next_poll_at=timezone.now() + timedelta(seconds=delay),
    )
    logger.warning(
        "connector poll: %s (%s) backing off %ds after error: %s",
        credential.name,
        credential.connector_type,
        delay,
        exc,
    )
    return {"status": "error", "retry_after": delay, "error": str(exc)}


def _run_adapter_chunk(credential, cursor: dict) -> dict:
    """Provider-blind chunk: adapter.fetch_page → upsert → checkpoint cursor."""
    from overbae.models import ConnectorCredential, ConnectorSyncRun
    from overbae.services.connectors import get_adapter

    adapter = get_adapter(credential)
    page = adapter.fetch_page(cursor)

    config = credential.active_config()
    target_project = (
        config.target_project if config and config.target_project else credential.project
    )
    run_mode = ConnectorSyncRun.Mode.LIVE if page.mode == "live" else ConnectorSyncRun.Mode.BACKFILL

    # Empty backfill completion (no windows left) — flip to LIVE without a run row.
    if page.mode == "backfill" and page.done and not page.units and page.window_from is None:
        if page.next_state.get("progress"):
            checkpoint_progress(credential, page.next_state["progress"], gained=0, done=True)
        _save_sync_state(
            credential,
            sync_status=ConnectorCredential.SyncStatus.LIVE,
            sync_cursor=page.next_state,
            sync_error="",
            sync_retry_count=0,
            last_synced_at=timezone.now(),
            next_poll_at=timezone.now() + timedelta(seconds=credential.poll_interval_seconds),
        )
        return {"status": "backfill_complete", "imported": credential.backfill_imported}

    run = ConnectorSyncRun.objects.create(
        credential=credential,
        config_version=config.version if config else None,
        mode=run_mode,
        window_from=page.window_from,
        window_to=page.window_to,
    )

    run.traces_seen = len(page.units)
    trace_attribute = f"{adapter.source}.trace_id"
    page_spans = (
        span
        for unit in page.units
        for span in adapter.to_span_dicts(unit, credential=credential, project=target_project)
    )
    try:
        for created in upsert_spans(target_project, page_spans):
            run.spans_created += created
        # Pages can repeat a tree and chunks can retry or die, so the stored spans are counted.
        spans, traces = count_imported(credential, trace_attribute)
    except Exception as exc:
        run.status = ConnectorSyncRun.Status.FAILED
        run.error = str(exc)[:1000]
        run.finished_at = timezone.now()
        run.save()
        raise

    run.status = ConnectorSyncRun.Status.COMPLETED
    run.finished_at = timezone.now()
    run.save()

    credential.refresh_from_db()
    gained, new_traces = max(0, traces - credential.total_traces_imported), traces
    _save_sync_state(credential, total_spans_imported=spans, total_traces_imported=traces)

    if page.mode == "backfill" and page.next_state.get("progress"):
        checkpoint_progress(credential, page.next_state["progress"], gained=gained, done=page.done)

    if page.done:
        _save_sync_state(
            credential,
            sync_status=ConnectorCredential.SyncStatus.LIVE,
            sync_cursor=page.next_state,
            backfill_imported=new_traces
            if page.mode == "backfill"
            else credential.backfill_imported,
            backfill_total=new_traces if page.mode == "backfill" else credential.backfill_total,
            sync_error="",
            sync_retry_count=0,
            last_synced_at=timezone.now(),
            next_poll_at=timezone.now() + timedelta(seconds=credential.poll_interval_seconds),
        )
        status = "live" if page.mode == "live" else "backfill_complete"
        return {
            "status": status,
            "imported": run.spans_created if page.mode == "live" else new_traces,
            "traces": run.traces_seen,
        }

    _save_sync_state(
        credential,
        sync_status=(
            ConnectorCredential.SyncStatus.LIVE
            if page.mode == "live"
            else ConnectorCredential.SyncStatus.BACKFILLING
        ),
        sync_cursor=page.next_state,
        backfill_imported=(new_traces if page.mode == "backfill" else credential.backfill_imported),
        backfill_total=credential.backfill_total,
        sync_error="",
        sync_retry_count=0,
        last_synced_at=timezone.now(),
        next_poll_at=None,
    )
    return {
        "status": "live_continuing" if page.mode == "live" else "backfilling",
        "imported": run.spans_created if page.mode == "live" else new_traces,
        "windows_remaining": page.next_state.get("windows_remaining"),
    }


@task("background", deadline=_CHUNK_DEADLINE, alone=True, about="ConnectorCredential.project")
def import_connector_run(credential_id, run_id):
    """One chunk of an import that a request asked for."""
    from overbae.services.connectors import imports

    imports.advance(credential_id, run_id)


@task(
    "background",
    deadline=_CHUNK_DEADLINE,
    recheck=_CHUNK_DEADLINE + 60,
    about="ConnectorCredential.project",
)
def follow_connector(credential_id):
    """Pull a connector's next slice when it is due: a backfill chains its slices, and
    auto-sync polls."""
    from overbae.models import ConnectorCredential

    result = sync_connector_chunk(credential_id)
    if result["status"] in ("backfilling", "live_continuing", "deadline_resumed"):
        return 2
    credential = ConnectorCredential.objects.filter(pk=credential_id, is_active=True).first()
    if credential is None or result.get("reason") == "unsupported_connector_type":
        return None
    # A chunk that lost its worker holds the lease until it lapses, also for a manual sync.
    if credential.auto_sync_enabled or result.get("reason") == "leased":
        return max(until(credential.next_poll_at), 2)
    return result.get("retry_after")


def sync_connector_chunk(credential_id: str) -> dict:
    """Pull one resumable slice of traces for a connector (backfill or live)."""
    from overbae.models import ConnectorCredential
    from overbae.services.connectors import registered_sources
    from overbae.services.connectors.sync import prepare_connector_sync

    credential = ConnectorCredential.objects.filter(id=credential_id, is_active=True).first()
    if not credential:
        return {"status": "skipped", "reason": "credential_missing_or_inactive"}
    if credential.connector_type not in registered_sources():
        return {"status": "skipped", "reason": "unsupported_connector_type"}

    # next_poll_at doubles as the chunk's lease. The heartbeat renews it only while it
    # still holds the value this chunk last wrote, so the chunk's own reschedule ends it.
    lease = {"until": heartbeat.lease_end()}
    claimed = (
        ConnectorCredential.objects.filter(pk=credential.pk)
        .filter(Q(next_poll_at__isnull=True) | Q(next_poll_at__lte=timezone.now()))
        .update(next_poll_at=lease["until"])
    )
    if not claimed:
        return {"status": "skipped", "reason": "leased"}

    def renew():
        until = heartbeat.lease_end()
        if ConnectorCredential.objects.filter(pk=credential.pk, next_poll_at=lease["until"]).update(
            next_poll_at=until
        ):
            lease["until"] = until

    # Preparation can delete every imported span on a recarve, so it runs under the lease.
    beat = heartbeat.start(renew, owner=f"connector sync {credential.pk}")
    try:
        credential.refresh_from_db()
        prepare_connector_sync(credential)

        cursor = dict(credential.sync_cursor or {})
        if "mode" not in cursor:
            cursor["mode"] = "live" if cursor.get("watermark") else "backfill"

        try:
            return _run_adapter_chunk(credential, cursor)
        except DeadlineExceededError:
            ConnectorCredential.objects.filter(pk=credential.pk).update(next_poll_at=None)
            return {"status": "deadline_resumed"}
        except Exception as exc:
            return _apply_backoff(credential, exc)
    finally:
        beat.set()


@task(
    "background",
    once=True,
    retry=RetryStrategy(max_attempts=10, linear_wait=30),
    about="ConnectorCredential.project",
)
def relabel_connector(credential_id):
    """The spans are in the collector, so they follow the saved mapping instead of changing
    with it."""
    from overbae.models import ConnectorCredential

    credential = ConnectorCredential.objects.filter(pk=credential_id).first()
    if credential is not None:
        relabel_connector_capabilities(credential)


def sweep_abandoned_drafts() -> dict:
    """Delete wizard drafts whose setup was never finished.

    A draft is created on verify and holds the unique (project, type, name) slot,
    so an orphan blocks re-running setup. The browser-side discard cannot be
    relied on — a closed tab never sends it.
    """
    from overbae.models import ConnectorCredential

    stale = ConnectorCredential.objects.filter(
        configs__isnull=True, created_at__lte=timezone.now() - _DRAFT_TTL
    )
    deleted = 0
    for credential in stale:
        credential.delete()
        deleted += 1
    return {"status": "ok", "deleted": deleted}
