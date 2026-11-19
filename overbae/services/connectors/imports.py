from django.db import transaction
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import ConnectorCredential, ConnectorSyncRun
from overbae.services.connectors import get_adapter, registered_sources


def connector(project, identifier):
    credential = ConnectorCredential.objects.filter(
        pk=identifier, project=project, is_active=True
    ).first()
    config = credential.active_config() if credential else None
    if not credential or credential.connector_type not in registered_sources() or config is None:
        raise InputValidationError("Select a configured trace provider from this project")
    if config.target_project_id and config.target_project_id != project.pk:
        raise InputValidationError("The connector imports into a different project")
    return credential, config


@transaction.atomic
def request(project, *, connector_id, request_key, max_pages):
    credential = (
        ConnectorCredential.objects.select_for_update()
        .filter(pk=connector_id, project=project)
        .first()
    )
    if credential is None:
        raise InputValidationError("Select a configured trace provider from this project")
    previous = credential.runs.filter(request_key=request_key).first()
    if previous:
        if previous.request["max_pages"] != max_pages:
            raise InputValidationError("This request key already identifies a different import")
        return previous
    credential, config = connector(project, connector_id)
    spec = {"max_pages": max_pages, "config_version": config.version}
    run = ConnectorSyncRun.objects.create(
        credential=credential,
        request_key=request_key,
        request=spec,
        config_version=config.version,
        mode="manual",
        status="queued",
        result={"cursor": {"mode": "backfill"}, "pages": 0, "trace_ids": []},
    )
    enqueue(run)
    return run


def enqueue(run):
    # The task delegates requested imports to this service.
    from overbae.tasks.connector_sync import sync_connector_chunk

    transaction.on_commit(
        lambda: sync_connector_chunk.delay(str(run.credential_id), str(run.pk)), robust=True
    )


@transaction.atomic
def advance(credential_id, run_id):
    # Reuse native ingestion, scoring and deduplication for every provider.
    from overbae.tasks.connector_sync import upsert_spans

    run = (
        ConnectorSyncRun.objects.select_for_update()
        .select_related("credential__project")
        .get(pk=run_id, credential_id=credential_id)
    )
    if run.status not in {"queued", "running"}:
        return {"state": run.status}
    try:
        credential, config = connector(run.credential.project, credential_id)
        if config.version != run.config_version:
            raise InputValidationError("Connector configuration changed; start a new import")
        adapter = get_adapter(credential)
        page = adapter.fetch_page(run.result["cursor"])
        traces = set(run.result["trace_ids"])
        with transaction.atomic():
            for unit in page.units:
                spans = adapter.to_span_dicts(
                    unit, credential=credential, project=credential.project
                )
                run.spans_created += upsert_spans(credential.project, spans, credential=credential)
                traces.update(str(span["trace_id"]) for span in spans)
            if len(traces) > 10000:
                raise InputValidationError(
                    "The import exceeds the dataset trace limit; narrow the connector window"
                )
        run.traces_seen = len(traces)
        pages = run.result["pages"] + 1
        run.result = {"cursor": page.next_state, "pages": pages, "trace_ids": sorted(traces)}
        run.window_from = run.window_from or page.window_from
        run.window_to = page.window_to or run.window_to
        if page.done:
            run.status = "completed"
            run.finished_at = timezone.now()
        elif pages >= run.request["max_pages"]:
            raise InputValidationError(
                "Import page limit reached before completion; no dataset was published"
            )
        else:
            run.status = "queued"
            enqueue(run)
    except Exception as exc:
        run.status = "failed"
        run.error = str(exc)[:2000]
        run.finished_at = timezone.now()
    run.save()
    return {"state": run.status, "error": run.error}
