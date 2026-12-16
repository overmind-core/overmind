from uuid import UUID

from pydantic import Field

from overbae.models import ConnectorSyncRun
from overbae.services.agents import findings
from overbae.services.agents.contracts import NativeObservation
from overbae.services.connectors import imports
from overbae.services.connectors.sync import require_ready
from overbae.services.context_graph import fingerprint
from overbae.services.platform_operations import lifecycle
from overbae.services.platform_operations.contracts import Arguments, Operation, Result


class Sync(Arguments):
    connector: UUID
    max_pages: int = Field(default=100, ge=1, le=1000)


class Proposed(Result):
    plan: dict


def propose(caller, args):
    credential, config = imports.connector(caller.project, args.connector)
    require_ready(credential)
    plan = {
        "connector": str(credential.pk),
        "source": imports.source_descriptor(credential, config),
        "source_fingerprint": imports.configuration_fingerprint(credential, config),
        "max_pages": args.max_pages,
    }
    return {"plan": {**plan, "fingerprint": fingerprint(plan)}}


def start(action):
    plan = action.result["plan"]
    run = imports.request(
        action.run.task.project,
        connector_id=plan["connector"],
        request_key=f"agent-connector:{action.pk}",
        max_pages=plan["max_pages"],
        source_fingerprint=plan["source_fingerprint"],
    )
    action.result.update(connector_sync=str(run.pk), state=run.status)
    action.save(update_fields=["result"])


def owned(action):
    return ConnectorSyncRun.objects.select_related("credential__project").get(
        pk=action.result["connector_sync"],
        credential__project_id=action.run.task.project_id,
        request_key=f"agent-connector:{action.pk}",
    )


def observe(action):
    run = owned(action)
    result = {
        **action.result,
        "state": run.status,
        "pages": run.result["pages"],
        "traces_seen": run.measured_counts["traces_seen"],
        "spans_created": run.measured_counts["spans_created"],
        "counts_status": run.counts_status,
        "error": run.error,
    }
    if run.status == "cancelled":
        return NativeObservation(state="cancelled", cancellation_acknowledged=True, result=result)
    if run.status == "completed":
        return NativeObservation(state="succeeded", result=result)
    if run.status == "failed":
        return NativeObservation(state="failed", result=result)
    return NativeObservation(
        state="cancel_requested" if run.result.get("stop") == "cancelled" else "running",
        result=result,
    )


def settle(action):
    imports.recover(owned(action))
    return observe(action)


def cancel(action):
    imports.cancel(owned(action))
    return observe(action)


def native_identity(action):
    run = owned(action)
    return [lifecycle.reference("connector_sync", run, run.request, request_key=run.request_key)]


def outputs(result):
    return (
        {"execution": [f"connector_sync:{result['connector_sync']}"]}
        if result.get("state") == "completed"
        else {}
    )


def check_acceptance(caller, action, request):
    observed = observe(action)
    return findings.completed_native(caller, action, request, observed, outputs(observed.result))


OPERATIONS = (
    Operation(
        "sync_connector",
        "Import traces from an already configured and approved project connector. Pins its source and returns the exact retained import execution, observed counts and partial failures. Does not configure credentials or create a dataset.",
        Sync,
        propose,
        Proposed,
        "propose",
        "bot",
        start_action=start,
        execution="async",
        native_identity=native_identity,
        settle_action=settle,
        cancellation="cooperative",
        cancel_action=cancel,
        acceptance_validators=("execution.completed.v1",),
        check_acceptance=check_acceptance,
        receipt_fields=(
            "connector_sync",
            "state",
            "pages",
            "traces_seen",
            "spans_created",
            "counts_status",
            "error",
        ),
        output_kinds=("execution",),
        outputs=outputs,
    ),
)
