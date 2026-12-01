"""Versioned sync-config creation for connectors."""

from __future__ import annotations

from typing import Any

from django.utils import timezone

from overbae.services.connectors.sync import restart_connector_import

_UNSET = object()


def save_sync_config(
    credential,
    *,
    source_project_id: str = "",
    target_project=None,
    lookback_days: Any = _UNSET,
    backfill_from: Any = _UNSET,
    backfill_to: Any = _UNSET,
) -> Any:
    """Create the next config version and restart the import for it, or return the active
    config when nothing differs."""
    from overbae.models import ConnectorSyncConfig

    prev = credential.active_config()
    values = {
        "source_project_id": source_project_id or (prev.source_project_id if prev else ""),
        "target_project": target_project or (prev.target_project if prev else None),
        "lookback_days": lookback_days
        if lookback_days is not _UNSET
        else (prev.lookback_days if prev else None),
        "backfill_from": prev.backfill_from
        if backfill_from is _UNSET and prev
        else (None if backfill_from is _UNSET else backfill_from),
        "backfill_to": prev.backfill_to
        if backfill_to is _UNSET and prev
        else (None if backfill_to is _UNSET else backfill_to),
    }
    # A retried or unedited save is the config already in force, not a new import.
    if prev and all(getattr(prev, field) == value for field, value in values.items()):
        return prev
    config = ConnectorSyncConfig.objects.create(
        credential=credential,
        version=(prev.version + 1) if prev else 1,
        effective_from=timezone.now(),
        **values,
    )

    if prev is not None:
        # Each save compares with the version it replaced, so concurrent saves still see
        # a source change.
        restart_connector_import(
            credential, source_changed=config.source_project_id != prev.source_project_id
        )
    elif credential.auto_sync_enabled:
        # First config + auto-sync: kick a normal backfill.
        from overbae.tasks.connector_sync import sync_connector_chunk

        type(credential).objects.filter(pk=credential.pk).update(next_poll_at=None)
        sync_connector_chunk.apply_async(args=[str(credential.id)])

    return config
