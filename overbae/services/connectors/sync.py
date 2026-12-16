"""Public connector-sync dispatch shared by API and MCP callers."""

from __future__ import annotations

import json
import uuid

from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.models import ConnectorCredential, ConnectorSyncRun, Project
from overbae.services import otel_collector
from overbae.services.connectors.registry import capabilities_for
from overbae.services.connectors.schema import CONNECTOR_CREDENTIAL_ID_ATTR


def needs_mapping_approval(connector: ConnectorCredential) -> bool:
    return bool(connector.pending_capability_mapping) or not connector.capability_mapping_confirmed


def needs_credentials(connector: ConnectorCredential) -> bool:
    if not connector.is_active or not connector.api_key:
        return True
    capabilities = capabilities_for(connector.connector_type)
    return bool(capabilities and capabilities.needs_secret and not connector.api_secret)


def needs_source_project(connector: ConnectorCredential) -> bool:
    capabilities = capabilities_for(connector.connector_type)
    if not capabilities or not capabilities.needs_source_project:
        return False
    config = connector.active_config()
    return config is None or not (config.source_project_id or "").strip()


def require_ready(credential):
    if needs_credentials(credential):
        raise InputValidationError("Connector credentials are unavailable")
    if credential.active_config() is None or needs_source_project(credential):
        raise InputValidationError("The connector source is not configured")
    if needs_mapping_approval(credential):
        raise InputValidationError("The connector mapping has not been approved")
    if credential.connector_type == "langsmith":
        try:
            uuid.UUID(credential.active_config().source_project_id)
        except ValueError as error:
            raise InputValidationError(
                "Select the canonical LangSmith source project ID"
            ) from error


def boundary_import_key(mapping: dict | None) -> str:
    payload = mapping if isinstance(mapping, dict) else {}
    return json.dumps(
        {
            "key": payload.get("key") or "",
            "names": sorted(str(name) for name in (payload.get("names") or [])),
            "source": payload.get("source") or "",
        },
        separators=(",", ":"),
    )


def will_recarve(credential) -> bool:
    stored = credential.imported_boundary_key or ""
    if not stored:
        return False
    return stored != boundary_import_key(credential.capability_mapping)


def import_projects(credential) -> set:
    """Every project whose spans a sync, a new config or a remap of this connector writes
    or deletes: its own and each config's target."""
    targets = credential.configs.exclude(target_project=None).values_list(
        "target_project_id", flat=True
    )
    return {credential.project_id, *targets}


def connector_imported_spans(credential):
    cred_id = str(credential.id)
    return [
        span
        for project_id in import_projects(credential)
        for span in otel_collector.iter_spans(project_id)
        if (span.resource_attrs or {}).get(CONNECTOR_CREDENTIAL_ID_ATTR) == cred_id
    ]


@transaction.atomic
def reset_connector_import(credential) -> int:
    """Delete this credential's imported spans and rewind its sync cursor. Only the running
    chunk calls this, so ``next_poll_at``, its lease, stays as it is."""
    from overbae.models import ConnectorCredential

    projects = sorted(import_projects(credential), key=str)
    for project_id in projects:
        Project.objects.lock(project_id)
    if ConnectorSyncRun.objects.filter(
        credential=credential, request_key__isnull=False, status__in=("queued", "running")
    ).exists():
        raise InputValidationError(
            "The retained connector import must settle before its source is reset"
        )
    count = sum(
        otel_collector.delete_connector_spans(project_id, str(credential.pk))
        for project_id in import_projects(credential)
    )
    ConnectorCredential.objects.filter(pk=credential.pk).update(
        sync_cursor={},
        sync_status=ConnectorCredential.SyncStatus.IDLE,
        total_spans_imported=0,
        total_traces_imported=0,
        backfill_imported=0,
        backfill_total=None,
        sync_error="",
    )
    credential.refresh_from_db()
    return count


# Any stored key other than the live one makes the next chunk recarve under its lease.
# Each save writes its own marker, so a chunk adopting the key cannot erase a later one.
SOURCE_CHANGED = "source-changed"


def restart_connector_import(credential, *, source_changed: bool) -> None:
    """After new settings, import the configured range again. Spans from the same source
    project stay, since the import upserts them. Spans from a previous source project are
    removed by the next chunk, so two sources never mix in one project."""
    from overbae.models import ConnectorCredential

    ConnectorCredential.objects.filter(pk=credential.pk).update(
        sync_cursor={},
        sync_status=ConnectorCredential.SyncStatus.IDLE,
        sync_error="",
        next_poll_at=None,
        **(
            {"imported_boundary_key": f"{SOURCE_CHANGED}:{uuid.uuid4().hex}"}
            if source_changed
            else {}
        ),
    )


def prepare_connector_sync(credential) -> bool:
    """Adopt or recarve so this sync uses the live mapping.names as trace roots.

    An empty stored key is first-seen: adopt without wiping. A changed source or
    names set, or a changed source project, wipes imported spans because incremental
    upsert would keep the old grouping. Assignments-only changes do not recarve.
    """
    from overbae.models import ConnectorCredential

    current = boundary_import_key(credential.capability_mapping)
    stored = credential.imported_boundary_key or ""
    recarving = bool(stored) and stored != current
    if recarving:
        reset_connector_import(credential)
    # A source change saved since the read keeps its marker, so the next chunk recarves.
    if stored != current and ConnectorCredential.objects.filter(
        pk=credential.pk, imported_boundary_key=stored
    ).update(imported_boundary_key=current):
        credential.imported_boundary_key = current
    return recarving


def enqueue_connector_sync(credential) -> None:
    """Reset the manual-sync lease and enqueue one connector chunk."""
    from overbae.models import ConnectorCredential
    from overbae.tasks.connector_sync import sync_connector_chunk

    # The chunk skips either connector, so a queued one would show "backfilling" for good.
    if not credential.is_active or credential.active_config() is None:
        raise InputValidationError("Connect and configure this connector before syncing.")
    updates = {
        "next_poll_at": None,
        "sync_error": "",
        "sync_retry_count": 0,
    }
    cursor = credential.sync_cursor or {}
    if will_recarve(credential):
        updates["sync_status"] = ConnectorCredential.SyncStatus.BACKFILLING
        updates["sync_cursor"] = {}
    elif cursor.get("mode") != "live":
        updates["sync_status"] = ConnectorCredential.SyncStatus.BACKFILLING
    elif not credential.total_traces_imported:
        updates["sync_status"] = ConnectorCredential.SyncStatus.BACKFILLING
        updates["sync_cursor"] = {}
    ConnectorCredential.objects.filter(pk=credential.pk).update(**updates)
    sync_connector_chunk.apply_async(args=[str(credential.id)])
