from django.db import transaction
from django.utils import timezone

from overbae import jobs
from overbae.core.errors import InputValidationError
from overbae.models import ConnectorCredential, ConnectorSyncRun, ResearchAction
from overbae.services.connectors import get_adapter, registered_sources
from overbae.services.connectors.sync import count_imported
from overbae.services.context_graph import fingerprint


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


def source_descriptor(credential, config):
    return {
        "connector": str(credential.pk),
        "provider": credential.connector_type,
        "endpoint_fingerprint": fingerprint(credential.base_url),
        "capability_mapping_fingerprint": fingerprint(credential.capability_mapping),
        "configuration": str(config.pk),
        "version": config.version,
        "source_project": config.source_project_id,
        "target_project": str(config.target_project_id) if config.target_project_id else None,
        "lookback_days": config.lookback_days,
        "backfill_from": config.backfill_from.isoformat() if config.backfill_from else None,
        "backfill_to": config.backfill_to.isoformat() if config.backfill_to else None,
    }


def configuration_fingerprint(credential, config):
    return fingerprint(source_descriptor(credential, config))


def retained_fingerprint(run):
    source = run.request.get("source")
    identity = run.request.get("source_fingerprint")
    if (
        not isinstance(source, dict)
        or not identity
        or source.get("connector") != str(run.credential_id)
        or source.get("version") != run.config_version
        or fingerprint(source) != identity
    ):
        raise InputValidationError("The admitted connector configuration is unavailable")
    return identity


def require_owner(run, *, consumer_action=None):
    if not run.request_key.startswith("research:"):
        return
    # Research platform operations call this connector service at admission.
    from overbae.services import execution_mandates, experiment_execution

    action = (
        ResearchAction.objects.select_related("agent__assignment")
        .filter(
            pk=run.request_key.removeprefix("research:"),
            agent__assignment__project_id=run.credential.project_id,
            tool="platform",
        )
        .first()
    )
    authority = action
    if consumer_action is not None:
        if (
            action is None
            or run.status != "completed"
            or consumer_action.agent.assignment_id != action.agent.assignment_id
            or consumer_action.tool != "platform"
            or consumer_action.arguments.get("name") != "create_trace_dataset"
        ):
            raise InputValidationError("The landing does not consume this completed import")
        receipt, _ = experiment_execution.retained_node(action)
        if (
            receipt.state != "completed"
            or action.state != "completed"
            or action.result != {"native": "connector_sync", "id": str(run.pk)}
            or receipt.outputs.get("traces") != consumer_action.experiment_inputs.get("traces")
        ):
            raise InputValidationError("The completed import differs from its retained output")
        authority = consumer_action
    if (
        action is None
        or action.arguments.get("name") != "import_traces"
        or str(action.arguments.get("arguments", {}).get("connector")) != str(run.credential_id)
        or execution_mandates.require_import(
            action.agent.assignment, run.credential_id, action=authority
        )
        != retained_fingerprint(run)
    ):
        raise InputValidationError("The import's execution authority is unavailable")


@transaction.atomic
def request(project, *, connector_id, request_key, max_pages, source_fingerprint=None):
    credential = (
        ConnectorCredential.objects.select_for_update()
        .filter(pk=connector_id, project=project)
        .first()
    )
    if credential is None:
        raise InputValidationError("Select a configured trace provider from this project")
    previous = credential.runs.filter(request_key=request_key).first()
    if previous:
        if previous.request["max_pages"] != max_pages or (
            source_fingerprint is not None and retained_fingerprint(previous) != source_fingerprint
        ):
            raise InputValidationError("This request key already identifies a different import")
        return previous
    credential, config = connector(project, connector_id)
    identity = configuration_fingerprint(credential, config)
    if source_fingerprint is not None and source_fingerprint != identity:
        raise InputValidationError(
            "The configured import source differs from its execution mandate"
        )
    spec = {
        "max_pages": max_pages,
        "config_version": config.version,
        "source_fingerprint": identity,
        "source": source_descriptor(credential, config),
    }
    run = ConnectorSyncRun.objects.create(
        credential=credential,
        request_key=request_key,
        request=spec,
        config_version=config.version,
        mode="manual",
        status="queued",
        result={"cursor": {"mode": "backfill", "import_run": True}, "pages": 0, "trace_ids": []},
    )
    enqueue(run)
    return run


def enqueue(run):
    # The task delegates requested imports to this service.
    from overbae.tasks.connector_sync import import_connector_run

    jobs.enqueue(import_connector_run, run.credential_id, run.pk)


@transaction.atomic
def advance(credential_id, run_id):
    # Reuse native ingestion, scoring and deduplication for every provider.
    from overbae.tasks.connector_sync import upsert_spans

    # Not the project's row: this transaction downloads a page, and work starts lock that row.
    run = (
        ConnectorSyncRun.objects.select_for_update(of=("self", "credential"))
        .select_related("credential__project")
        .get(pk=run_id, credential_id=credential_id)
    )
    if run.status not in {"queued", "running"}:
        return {"state": run.status}
    try:
        require_owner(run)
        credential, config = connector(run.credential.project, credential_id)
        if config.version != run.config_version or configuration_fingerprint(
            credential, config
        ) != retained_fingerprint(run):
            raise InputValidationError("Connector configuration changed; start a new import")
        adapter = get_adapter(credential)
        page = adapter.fetch_page(run.result["cursor"])
        require_owner(run)
        traces = set(run.result["trace_ids"])
        spans = [
            span
            for unit in page.units
            for span in adapter.to_span_dicts(
                unit, credential=credential, project=credential.project
            )
        ]
        before, _ = count_imported(credential)
        upsert_spans(credential.project, spans)
        run.spans_created += max(0, count_imported(credential)[0] - before)
        traces.update(str(span["trace_id"]) for span in spans)
        if len(traces) > 10000:
            raise InputValidationError(
                "The import exceeds the dataset trace limit; narrow the connector window"
            )
        run.traces_seen = len(traces)
        pages = run.result["pages"] + 1
        run.result = {
            "cursor": {**page.next_state, "import_run": True},
            "pages": pages,
            "trace_ids": sorted(traces),
        }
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
