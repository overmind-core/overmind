import base64
import hashlib
import json
import logging

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import (
    AgentAction,
    ConnectorCredential,
    ConnectorSyncRun,
    Project,
    ResearchAction,
)
from overbae.services import otel_collector
from overbae.services.connectors import get_adapter, registered_sources
from overbae.services.context_graph import fingerprint
from overbae.services.datasets import heartbeat

logger = logging.getLogger(__name__)
MAX_PAGE_BYTES = 32 * 1024 * 1024
IMPORT_MARKER = "overmind.connector.import_page"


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
        "credential_fingerprint": fingerprint([credential.api_key, credential.api_secret]),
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
    if run.request_key.startswith("agent-connector:"):
        from overbae.services.connectors.sync import require_ready
        from overbae.services.platform_operations import lifecycle  # Registry owns this adapter.

        action = (
            AgentAction.objects.select_related("run__task")
            .filter(
                pk=run.request_key.removeprefix("agent-connector:"),
                run__task__project_id=run.credential.project_id,
                operation="sync_connector",
                result__connector_sync=str(run.pk),
            )
            .first()
        )
        if action is None or consumer_action is not None:
            raise InputValidationError("The import's canonical agent action is unavailable")
        require_ready(run.credential)
        lifecycle.require_authority(
            action,
            {
                "kind": "connector_sync",
                "id": str(run.pk),
                "request_key": run.request_key,
            },
        )
        return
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
    Project.objects.lock(project.pk)
    if not isinstance(max_pages, int) or isinstance(max_pages, bool) or not 1 <= max_pages <= 1000:
        raise InputValidationError("Import page limit must be between 1 and 1000")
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
        recover(previous)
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
    from overbae.tasks.connector_sync import sync_connector_chunk  # Worker calls this service.

    transaction.on_commit(
        lambda: sync_connector_chunk.apply_async(
            args=[str(run.credential_id), str(run.pk)],
            task_id=f"connector-import:{run.pk}:{run.result['pages']}",
        ),
        robust=True,
    )


def recover(run):
    if run.status == "queued" or (
        run.status == "running" and (run.lease_until is None or run.lease_until <= timezone.now())
    ):
        enqueue(run)


def locked(credential_id, run_id):
    project_id = ConnectorCredential.objects.values_list("project_id", flat=True).get(
        pk=credential_id
    )
    Project.objects.lock(project_id)
    return (
        ConnectorSyncRun.objects.select_for_update(of=("self", "credential"))
        .select_related("credential__project")
        .get(pk=run_id, credential_id=credential_id)
    )


def current_source(run):
    require_owner(run)
    credential, config = connector(run.credential.project, run.credential_id)
    if configuration_fingerprint(credential, config) != retained_fingerprint(run):
        raise InputValidationError("Connector configuration changed; start a new import")
    return credential, config


def held(run, attempt):
    return (
        run.status == "running"
        and run.attempt == attempt
        and run.lease_until is not None
        and run.lease_until > timezone.now()
    )


def release(run):
    run.attempt, run.lease_until = None, None


def page_bytes(run):
    manifest = run.result["publication"]
    with default_storage.open(manifest["file"], "rb") as stream:
        data = stream.read(MAX_PAGE_BYTES + 1)
    if len(data) != manifest["bytes"] or hashlib.sha256(data).hexdigest() != manifest["sha256"]:
        raise InputValidationError("The retained connector page changed")
    return json.loads(data)


def stage_page(run, attempt, adapter, page):
    with transaction.atomic():
        current = locked(run.credential_id, run.pk)
        if not held(current, attempt):
            return False
        current_source(current)
        spans = [
            span
            for unit in page.units
            for span in adapter.to_span_dicts(
                unit, credential=run.credential, project=run.credential.project
            )
        ]
        traces = sorted(
            set(current.result["trace_ids"]) | {str(span["trace_id"]) for span in spans}
        )
        if len(traces) > 10000:
            raise InputValidationError(
                "The import exceeds the trace limit; narrow the connector window"
            )
        otlp = json.dumps(
            otel_collector.spans_to_otlp(spans), sort_keys=True, separators=(",", ":")
        ).encode()
        if len(otlp) > 16 * 1024 * 1024:
            raise InputValidationError("The connector page exceeds the collector payload limit")
        payload = {
            "otlp_json": base64.b64encode(otlp).decode(),
            "trace_ids": traces,
            "cursor": {**page.next_state, "import_run": True},
            "done": page.done,
            "window_from": page.window_from,
            "window_to": page.window_to,
        }
        data = json.dumps(
            payload, cls=DjangoJSONEncoder, sort_keys=True, separators=(",", ":")
        ).encode()
        if len(data) > MAX_PAGE_BYTES:
            raise InputValidationError("The connector page exceeds the retained page size limit")
        digest = hashlib.sha256(data).hexdigest()
        key = f"connector-imports/{run.credential.project_id}/{run.pk}/{current.result['pages']}/{digest}.json"
        if not default_storage.exists(key):
            saved = default_storage.save(key, ContentFile(data))
            if saved != key:
                default_storage.delete(saved)
                raise InputValidationError("The connector page storage identity conflicted")
        current.result["publication"] = {
            "file": key,
            "sha256": digest,
            "bytes": len(data),
            "page": current.result["pages"],
            "source_cursor": current.result["cursor"],
            "format": "collector_receipt",
            "request_key": f"{current.pk}:{current.result['pages']}",
            "fingerprint": hashlib.sha256(otlp).hexdigest(),
        }
        current.result["counts_status"] = "pending_readback"
        current.save(update_fields=["result"])
    return True


def publication_receipt(run, *, cancel=False):
    publication = run.result["publication"]
    if publication.get("format") != "collector_receipt":
        raise InputValidationError("The retained page has no collector-owned acknowledgement")
    data = None if cancel else base64.b64decode(page_bytes(run)["otlp_json"], validate=True)
    return otel_collector.publish_trace_import(
        run.credential.project_id,
        request_key=publication["request_key"],
        fingerprint=publication["fingerprint"],
        otlp_json=data,
        cancel=cancel,
    )


def retain_partial(run):
    publication = run.result.get("publication")
    if publication and not publication.get("accounted"):
        receipt = publication_receipt(run, cancel=True)
        run.spans_created += receipt["created_spans"]
        run.result["trace_ids"] = sorted(set(run.result["trace_ids"]) | set(receipt["trace_ids"]))
        run.traces_seen = len(run.result["trace_ids"])
        publication.update(accounted=True, **receipt)


def publish_page(run, attempt):
    with transaction.atomic():
        current = locked(run.credential_id, run.pk)
        if not held(current, attempt):
            return {"state": current.status}
        current_source(current)
        publication = current.result["publication"]
        if (
            publication["page"] != current.result["pages"]
            or publication["source_cursor"] != current.result["cursor"]
        ):
            raise InputValidationError("The retained connector page does not match its cursor")
        payload = page_bytes(current)
        receipt = publication_receipt(current)
        if receipt["state"] == "cancelled":
            return stop(current, "cancelled")
        created = receipt["created_spans"]
        trace_ids = sorted(set(current.result["trace_ids"]) | set(receipt["trace_ids"]))
        current.spans_created += created
        current.traces_seen = len(trace_ids)
        pages = current.result["pages"] + 1
        current.result = {
            "cursor": payload["cursor"],
            "pages": pages,
            "trace_ids": trace_ids,
            "last_publication": {
                **publication,
                "observed_spans": receipt["observed_spans"],
                "created_spans": created,
            },
        }
        current.window_from = current.window_from or payload["window_from"]
        current.window_to = payload["window_to"] or current.window_to
        current.error = ""
        if payload["done"]:
            current.status = "completed"
            current.finished_at = timezone.now()
        elif pages >= current.request["max_pages"]:
            current.status = "failed"
            current.error = "Import page limit reached before completion"
            current.finished_at = timezone.now()
        else:
            current.status = "queued"
            enqueue(current)
        release(current)
        current.save()
        return {"state": current.status, "error": current.error}


def stop(run, state, *, error=""):
    run.result["stop"] = state
    run.error = error or run.error
    release(run)
    try:
        retain_partial(run)
    except otel_collector.CollectorError as exc:
        run.error = str(exc)[:2000]
        run.status = "running" if exc.retryable else "failed"
        run.result["counts_status"] = "pending_readback" if exc.retryable else "unavailable"
        if not exc.retryable:
            run.finished_at = timezone.now()
    except (InputValidationError, OSError, ValueError):
        run.status = "failed"
        run.result["counts_status"] = "unavailable"
        run.finished_at = timezone.now()
    else:
        run.status = state
        run.result["counts_status"] = "observed"
        run.finished_at = timezone.now()
    run.save()
    return {"state": run.status, "error": run.error}


def cancel(run):
    with transaction.atomic():
        current = locked(run.credential_id, run.pk)
        if current.status in {"queued", "running"}:
            stop(current, "cancelled")
        return current


def advance(credential_id, run_id):
    attempt = None
    beat = None
    try:
        with transaction.atomic():
            run = locked(credential_id, run_id)
            if run.status not in {"queued", "running"}:
                return {"state": run.status}
            if run.result.get("stop"):
                return stop(run, run.result["stop"])
            disposition = heartbeat.take(run, running=run.status == "running")
            if disposition == "held":
                return {"state": run.status}
            if disposition == "exhausted":
                return stop(run, "failed", error=heartbeat.STOPPED)
            attempt = run.attempt
            run.status = "running"
            run.save()
        with transaction.atomic():
            run = locked(credential_id, run_id)
            if not held(run, attempt):
                return {"state": run.status}
            credential, config = current_source(run)
        beat = heartbeat.hold(
            ConnectorSyncRun.objects.filter(pk=run.pk, attempt=attempt, status="running"),
            owner=f"connector import {run.pk}",
        )
        if not run.result.get("publication"):
            adapter = get_adapter(credential, config=config)
            page = adapter.fetch_page(run.result["cursor"])
            if not stage_page(run, attempt, adapter, page):
                return {"state": "superseded"}
        return publish_page(run, attempt)
    except Exception as exc:
        logger.exception("Requested connector import %s failed", run_id)
        with transaction.atomic():
            current = locked(credential_id, run_id)
            if attempt is None or not held(current, attempt):
                return {"state": current.status}
            current.error = str(exc)[:2000]
            if isinstance(exc, otel_collector.CollectorError) and exc.retryable:
                current.lease_until = None
                current.save(update_fields=["error", "lease_until"])
                return {"state": current.status, "error": current.error}
            return stop(current, "failed", error=current.error)
    finally:
        if beat is not None:
            beat.set()
