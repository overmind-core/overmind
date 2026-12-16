from datetime import datetime

from django.db import transaction

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import AgentAction, Cell, DatasetImport
from overbae.services import context_graph, trace_models
from overbae.services.agents import findings, tasks
from overbae.services.agents import receipts as action_receipts
from overbae.services.agents.contracts import NativeObservation
from overbae.services.agents.decisions import dispatch_authority
from overbae.services.datasets import dispatch, use
from overbae.services.datasets.selection import MAX_TRACE_IDS, TraceSource, TraceSourceError
from overbae.services.platform_operations import lifecycle as native_lifecycle


@transaction.atomic
def propose(action, parameters):
    task = action.run.task
    tasks.require_active(task)
    if not task.agent_id:
        raise InputValidationError("Delegate signal data preparation to a bot")
    if not isinstance(parameters, dict) or parameters.keys() - {"signal_event", "limit"}:
        raise InputValidationError("Supply a signal_event and optional trace limit")
    event = parameters.get("signal_event")
    limit = parameters.get("limit", 50)
    if not isinstance(event, str) or not event.strip() or len(event) > 128:
        raise InputValidationError("Choose a project signal event")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise InputValidationError("Select between one and 100 traces")
    try:
        source = TraceSource.parse({"filters": {"signal_event": event}, "limit": limit})
        ids = list(source.iter_trace_ids(task.project_id))
    except TraceSourceError as error:
        raise InputValidationError("Signal trace selection is unavailable") from error
    return propose_selection(action, ids, {"signal_event": event})


@transaction.atomic
def from_manifest(action, selection, additional=(), trace_ids=None, model_actions=None):
    if model_actions is None and trace_ids is None:
        task = action.run.task
        primary = action_receipts.authorized_read(task, selection)
        if primary.operation == "inspect_workload" and primary.result.get("role"):
            model_actions = []
            for source in [
                primary,
                *(action_receipts.authorized_read(task, pk) for pk in additional),
            ]:
                sample = source.result.get("capture", {}).get("parameters", {}).get("model_actions")
                if not sample:
                    raise InputValidationError(
                        "This workload page contains no verified stored inputs. Choose observed model actions with reproducible requests."
                    )
                model_actions.extend(sample)
            model_actions = list(dict.fromkeys(model_actions))
            if len(model_actions) > 100:
                raise InputValidationError("Capture at most 100 distinct model calls per dataset.")
    proposal, _ = manifest_source(action, selection, additional, trace_ids, model_actions)
    return proposal


def manifest_source(action, selection, additional=(), trace_ids=None, model_actions=None):
    task = action.run.task
    ids, fingerprints, cases = set(), {}, {}
    if model_actions is not None:
        if trace_ids or not task.agent_id:
            raise InputValidationError(
                "Capture exact model calls using authorized workload receipts"
            )
        sources = {}
        scope = None
        members = {}
        for identifier in [selection, *additional]:
            source = action_receipts.authorized_read(task, identifier)
            if source.operation != "inspect_workload" or not source.result.get("role"):
                raise InputValidationError("Choose a role-scoped workload receipt")
            binding = tuple(
                source.result.get(k) for k in ("service", "role", "action_tool", "start", "end")
            )
            if scope and binding != scope:
                raise InputValidationError(
                    "Combine call selections for the same role, operation and time window"
                )
            scope = binding
            sources[str(source.pk)] = source
            for member in source.retained.get("requests", []):
                if "action" in member:
                    previous = members.get(member["action"], {})
                    failures = set(previous.get("previous_failure_receipts", ()))
                    failures.update(member.get("previous_failure_receipts", ()))
                    members[member["action"]] = {
                        **member,
                        **({"previous_failure_receipts": sorted(failures)} if failures else {}),
                    }
        primary = next(iter(sources))
        cases = trace_models.invocation_cases(
            task.project,
            members.values(),
            model_actions,
            as_of=datetime.fromisoformat(sources[primary].result["end"]),
        )
        plan = {
            "operation": action.operation,
            "project": str(task.project_id),
            "selection": primary,
            **({"selections": sorted(sources)} if len(sources) > 1 else {}),
            "model_actions": sorted(set(map(str, model_actions))),
            "requests": len(cases),
            "inputs_fingerprint": context_graph.fingerprint(cases),
        }
        return {"plan": {**plan, "fingerprint": context_graph.fingerprint(plan)}}, {"rows": cases}
    for identifier in dict.fromkeys([selection, *additional]):
        selected = action_receipts.accessible(task, identifier)
        source = action_receipts.evidence_source(task, selected)
        if source.operation == "inspect_trace_evidence" or (
            source.operation == "inspect_workload"
            and source.result.get("view") == "completed_requests"
            and source.result.get("completion")
        ):
            result = (
                selected.result if selected.pk == source.pk else selected.result.get("page", {})
            )
            page = result.get("request_outcomes") or []
            if not page or any("input" not in row or "output" not in row for row in page):
                raise InputValidationError(
                    "Read a request_outcomes page with its recorded inputs and outputs"
                )
            for row in page:
                if row["action"] in cases and cases[row["action"]] != row:
                    raise InputValidationError(
                        "The retained pages disagree about the same completion"
                    )
                cases[row["action"]] = row
            fingerprints[str(selected.pk)] = context_graph.fingerprint(page)
            continue
        if source.operation not in {
            "inspect_signals",
            "select_trace_cases",
        } or not source.retained.get("trace_ids"):
            raise InputValidationError("Choose a retained trace selection")
        ids.update(source.retained["trace_ids"])
        fingerprints[str(source.pk)] = source.retained["fingerprint"]
    if not task.agent_id:
        raise InputValidationError("Delegate dataset capture to a bot")
    primary = next(iter(fingerprints))
    if cases:
        if ids or trace_ids is not None:
            raise InputValidationError("Capture request pages separately from trace selections")
        rows = sorted(cases.values(), key=lambda row: (row["completed_at"], row["action"]))
        plan = {
            "operation": action.operation,
            "project": str(task.project_id),
            "selection": primary,
            "selections": fingerprints,
            "requests": len(rows),
        }
        return {"plan": {**plan, "fingerprint": context_graph.fingerprint(plan)}}, {"rows": rows}
    if trace_ids is not None:
        requested = set(trace_ids)
        if not requested or not requested.issubset(ids):
            raise InputValidationError("Choose trace IDs contained in the retained selections")
        ids = requested
    if len(ids) > MAX_TRACE_IDS:
        raise InputValidationError("Choose a bounded set of traces available to this bot")
    origin = {"selection": primary, "selection_fingerprint": fingerprints[primary]}
    if len(fingerprints) > 1:
        origin["selections"] = fingerprints
    ordered = sorted(ids)
    return propose_selection(action, ordered, origin), {"traces": {"trace_ids": ordered}}


def propose_selection(action, ids, origin):
    task = action.run.task
    if not ids:
        raise InputValidationError("The selection has no project traces")
    plan = {
        "operation": action.operation,
        "project": str(task.project_id),
        "trace_ids": ids,
        **origin,
    }
    plan["fingerprint"] = context_graph.fingerprint(plan)
    return {"plan": plan}


def verified_source(action):
    plan = action.result["plan"]
    if action.operation == "capture_selection":
        current, source = manifest_source(
            action,
            plan["selection"],
            plan.get("selections", {}),
            plan.get("trace_ids"),
            plan.get("model_actions"),
        )
        if current["plan"]["fingerprint"] != plan["fingerprint"]:
            raise InputValidationError("The originating selection changed")
        return source
    return {"traces": {"trace_ids": plan["trace_ids"]}}


def start(action):
    task = action.run.task
    tasks.require_active(task)
    if (
        task.grant.get("operations") is not None
        and action.operation not in task.grant["operations"]
    ):
        raise InputValidationError("This trace capture is no longer authorized")
    plan = action.result["plan"]
    source = verified_source(action)
    dataset = dispatch.create_dataset(
        project=task.project,
        user=task.created_by,
        name=f"{'Model call cases' if plan.get('model_actions') else 'Signal evidence'} · {plan.get('signal_event') or plan['selection']}",
        source=source,
        infer_capability=False,
        agent_action=action.pk,
    )
    landing = dataset.import_run
    action.result = {
        **action.result,
        "dataset": str(dataset.pk),
        "import": str(landing.pk),
        "source_fingerprint": context_graph.fingerprint(landing.inputs["source"]),
    }
    action.save(update_fields=["result"])


def require_owner(landing):
    action = (
        AgentAction.objects.select_related("run__task")
        .filter(
            dispatch_authority(),
            pk=landing.inputs["agent_action"],
            operation__in=["capture_signal_traces", "capture_selection"],
            run__task__project_id=landing.dataset.project_id,
        )
        .first()
    )
    if (
        not action
        or action.result.get("import") != str(landing.pk)
        or str(landing.inputs.get("user_id")) != str(action.run.task.created_by_id)
        or action.result.get("dataset") != str(landing.dataset_id)
    ):
        raise DatasetError(
            "The trace import differs from its approved selection", code="permission_denied"
        )
    try:
        native_lifecycle.require_authority(
            action, {"kind": "dataset_import", "id": str(landing.pk), "request_key": None}
        )
        matches = context_graph.fingerprint(landing.inputs["source"]) == action.result.get(
            "source_fingerprint"
        )
        if not matches:
            raise InputValidationError("The import differs from the retained selection")
        grant = action.run.task.grant.get("operations")
        if grant is not None and action.operation not in grant:
            raise InputValidationError("Trace capture authorization has changed")
    except InputValidationError as error:
        raise DatasetError(
            f"The trace capture is no longer authorized: {error}", code="permission_denied"
        ) from error


def argument_checks(task, plan, cell):
    required = {"check_captured_tool_arguments", "query_dataset_version", "inspect_workload"}
    grant = task.grant.get("operations")
    if not plan.get("model_actions") or (grant is not None and not required.issubset(grant)):
        return []
    selectors = AgentAction.objects.filter(
        pk__in=plan.get("selections") or [plan["selection"]],
        run__task__project_id=task.project_id,
        operation="inspect_workload",
        state="succeeded",
    ).values_list("result__outcome__tool", "result__outcome__state")
    return [
        {
            "operation": "check_captured_tool_arguments",
            "parameters": {"cell": str(cell.pk), "tool": tool, "state": state},
        }
        for tool, state in sorted({(tool, state) for tool, state in selectors if tool and state})
    ]


def settle(action):
    task = action.run.task
    landing = DatasetImport.objects.get(
        pk=action.result["import"], dataset__project_id=task.project_id
    )
    if landing.state in {DatasetImport.State.QUEUED, DatasetImport.State.RUNNING}:
        return NativeObservation(state="running")
    cell = (
        Cell.objects.select_related("dataset")
        .filter(
            pk=landing.result.get("cells", {}).get(str(landing.dataset_id)),
            dataset_id=landing.dataset_id,
            state="ok",
        )
        .first()
    )
    result = dict(action.result)
    if landing.state == "complete" and cell:
        checks = argument_checks(task, action.result["plan"], cell)
        result.update(
            state="captured",
            cell=str(cell.pk),
            fingerprint=cell.fingerprint,
            selected=action.result["plan"].get(
                "requests", len(action.result["plan"].get("trace_ids", ()))
            ),
            rows=cell.rows,
            **({"current_argument_checks": checks} if checks else {}),
            columns=cell.columns,
            fit={
                **cell.fit(),
                **(
                    {"criteria_eval": use.rubric_readiness(cell)}
                    if action.result["plan"].get("model_actions")
                    else {}
                ),
            },
        )
    else:
        result.update(
            state="failed", error=landing.error or "No trace dataset version was retained"
        )
    return NativeObservation(
        state="succeeded" if result.get("state") == "captured" else "failed",
        result=result,
    )


def outputs(result):
    if result.get("state") == "captured" and result.get("cell"):
        return {"artifact": ["cell:" + result["cell"]]}
    return {}


def check_acceptance(caller, action, request):
    observed = settle(action)
    result = observed.result
    if (result.get("cell"), result.get("fingerprint")) != (
        action.result.get("cell"),
        action.result.get("fingerprint"),
    ):
        return findings.unavailable("changed_output", "The retained trace capture changed")
    stamps = (
        findings.cell_stamps(caller, [result], references=request.references)
        if result.get("cell")
        else {}
    )
    return findings.completed_native(
        caller, action, request, observed, outputs(result), stamps=stamps
    )


def receipts(task):
    return [
        {
            **{k: result["plan"][k] for k in ("selection", "signal_event") if k in result["plan"]},
            **{
                key: result[key]
                for key in (
                    "dataset",
                    "cell",
                    "fingerprint",
                    "selected",
                    "rows",
                    "columns",
                    "fit",
                    "current_argument_checks",
                )
                if key in result
            },
        }
        for result in AgentAction.objects.filter(
            run__task=task,
            operation__in=["capture_signal_traces", "capture_selection"],
            result__state="captured",
        )
        .order_by("created_at")
        .values_list("result", flat=True)
    ]


def native_identity(action):
    landing = DatasetImport.objects.get(
        pk=action.result["import"],
        dataset__project_id=action.run.task.project_id,
        inputs__agent_action=str(action.pk),
    )
    return [
        native_lifecycle.reference(
            "dataset_import", landing, {"dataset": landing.dataset_id, "inputs": landing.inputs}
        ),
        native_lifecycle.reference("dataset", landing.dataset, {"import": landing.pk}),
    ]


def authority_operations(action):
    plan = action.result["plan"]
    if action.operation != "capture_selection":
        return ()
    operations = set()
    for identifier in plan.get("selections") or [plan["selection"]]:
        source = action_receipts.evidence_source(
            action.run.task, action_receipts.reachable(action.run.task, identifier)
        )
        operation = native_lifecycle.operation_for(source)
        operations.update((source.operation, *operation.requires_operations))
    return operations
