import json

from django.db import transaction
from jsonschema import Draft202012Validator, FormatChecker

from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    ConnectorCredential,
    ConnectorSyncRun,
    DatasetImport,
    DecisionPerformanceRun,
    InferenceRequest,
    NativeEvaluationPlan,
    ResearchAction,
    ResearchArtifact,
)
from overbae.services import (
    context_graph,
    decision_performance,
    research,
    research_evidence,
    research_serving,
    serving_lease,
)
from overbae.services.connectors import imports as connector_imports
from overbae.services.datasets import dispatch, rows, store
from overbae.services.research_contract import Artifact


def retain(action, *, title, kind, path, data, metadata):
    artifact = research.retain(
        action, Artifact(title=title, kind=kind, path=path, metadata=metadata), data
    )
    return {
        "kind": kind,
        "artifact": str(artifact.pk),
        "path": path,
        "fingerprint": artifact.sha256,
    }


def check_data(source, row_schema, minimum_rows):
    rows.verify(source)
    Draft202012Validator.check_schema(row_schema)
    validator = Draft202012Validator(row_schema, format_checker=FormatChecker())
    errors, count, invalid = [], 0, 0
    for index, row in enumerate(store.iter_rows(rows.frame_path(source))):
        count += 1
        failures = list(validator.iter_errors(row))
        invalid += bool(failures)
        for error in failures[:3]:
            if len(errors) < 100:
                errors.append({"row": index, "path": list(error.path), "message": error.message})
    return {
        "passed": count >= minimum_rows and invalid == 0,
        "rows": count,
        "invalid_rows": invalid,
        "minimum_rows": minimum_rows,
        "errors": errors,
        "schema": row_schema,
    }


def invoke(action, name, request, *, source=None):
    assignment = action.agent.assignment
    project = assignment.project
    if name == "list_connectors":
        return [
            {
                "id": str(item.pk),
                "name": item.name,
                "provider": item.connector_type,
                "status": item.sync_status,
            }
            for item in ConnectorCredential.objects.filter(
                project=project, is_active=True
            ).order_by("name")
        ]
    if name == "import_traces":
        run = connector_imports.request(
            project,
            connector_id=request.connector,
            request_key=request.request_key,
            max_pages=request.max_pages,
        )
        return {"native": "connector_sync", "id": str(run.pk)}
    if name == "create_trace_dataset":
        return create_dataset(action, request)
    if name in {"check_data", "export_data"}:
        rows.verify(source)
        if name == "check_data":
            report = check_data(source, request.row_schema, request.minimum_rows)
            binding = retain(
                action,
                title="Data validation",
                kind="report",
                path="data-check.json",
                data=context_graph.canonical(report).encode(),
                metadata={
                    "cell": str(source.pk),
                    "fingerprint": source.fingerprint,
                    "report": report,
                },
            )
            return {
                "native": "data_check",
                "outputs": {"report": binding},
                "passed": report["passed"],
            }
        path = rows.frame_path(source)
        if path.stat().st_size > 64 * 1024 * 1024:
            raise InputValidationError("Dataset export exceeds the 64 MiB artifact limit")
        if request.format == "parquet":
            data = path.read_bytes()
        else:
            chunks, size = [], 0
            for row in store.iter_rows(path):
                chunk = (json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode()
                size += len(chunk)
                if size > 64 * 1024 * 1024:
                    raise InputValidationError("Dataset export exceeds the 64 MiB artifact limit")
                chunks.append(chunk)
            data = b"".join(chunks)
        binding = retain(
            action,
            title=source.title,
            kind="data",
            path=f"dataset.{request.format}",
            data=data,
            metadata={
                "cell": str(source.pk),
                "fingerprint": source.fingerprint,
                "format": request.format,
            },
        )
        return {"native": "data_export", "outputs": {"artifact": binding}}
    if name == "verify_deployment":
        validate_deployment(action, str(request.deployment))
        return {
            "native": "deployment_check",
            "outputs": {"deployment": action.experiment_inputs["deployment"]},
        }
    if name == "measure_serving":
        evaluation = NativeEvaluationPlan.objects.filter(
            pk=request.evaluation, project=project, state="completed"
        ).first()
        if not evaluation or action.experiment_inputs.get("scores", {}).get("evaluation") != str(
            evaluation.pk
        ):
            raise InputValidationError(
                "Connect a completed native decision evaluation; artifact and prediction-score reports are not serving workloads"
            )
        run = decision_performance.create(
            evaluation,
            name=request.name,
            request_key=request.request_key,
            workload=request.workload.model_dump(),
        )
        return {"native": "performance", "id": str(run.pk)}
    raise InputValidationError("Unknown native node operation")


@transaction.atomic
def create_dataset(action, request):
    action = (
        ResearchAction.objects.select_for_update()
        .select_related("agent__assignment")
        .get(pk=action.pk)
    )
    existing = DatasetImport.objects.filter(
        dataset__project=action.agent.assignment.project, inputs__research_action=str(action.pk)
    ).first()
    if existing:
        return {"native": "trace_dataset", "id": str(existing.pk)}
    assignment = action.agent.assignment
    run = ConnectorSyncRun.objects.filter(
        pk=request.sync, credential__project=assignment.project, status="completed"
    ).first()
    binding = action.experiment_inputs.get("traces", {})
    if (
        not run
        or binding.get("sync") != str(run.pk)
        or binding.get("fingerprint") != context_graph.fingerprint(run.result["trace_ids"])
    ):
        raise InputValidationError("Connect the exact completed trace import")
    if not run.result["trace_ids"]:
        raise InputValidationError("The import contains no traces")
    dataset = dispatch.create_dataset(
        project=assignment.project,
        user=assignment.created_by,
        name=request.name,
        intent=request.intent,
        source={"traces": {"trace_ids": run.result["trace_ids"]}},
        infer_capability=False,
    )
    landing = dataset.import_run
    landing.inputs = {**landing.inputs, "research_action": str(action.pk)}
    landing.save(update_fields=["inputs"])
    action.result = {"native": "trace_dataset", "id": str(landing.pk)}
    action.save(update_fields=["result"])
    return action.result


def validate_deployment(action, identifier):
    binding = action.experiment_inputs.get("deployment", {})
    model = research_serving.deployments(action.agent.assignment).filter(pk=identifier).first()
    if (
        not model
        or binding.get("deployment") != identifier
        or binding.get("generation") != str(model.deployment_generation)
        or binding.get("allocation") != model.serving_runtime.get("lease", {}).get("allocation")
    ):
        raise InputValidationError("Connect the exact owned deployment generation and allocation")
    return model


def observe(action):
    # Execution owns the canonical immutable-cell binding shape.
    from overbae.services.experiment_execution import cell_output

    result = action.result
    project = action.agent.assignment.project
    kind = result.get("native")
    if kind == "connector_sync":
        run = ConnectorSyncRun.objects.get(
            pk=result["id"], credential__project=project, request_key=f"research:{action.pk}"
        )
        if run.status == "queued":
            connector_imports.enqueue(run)
        return {
            "state": run.status,
            "error": run.error,
            "outputs": {
                "traces": {
                    "kind": "traces",
                    "sync": str(run.pk),
                    "connector": str(run.credential_id),
                    "fingerprint": context_graph.fingerprint(run.result["trace_ids"]),
                }
            }
            if run.status == "completed"
            else {},
        }
    if kind == "trace_dataset":
        run = DatasetImport.objects.get(pk=result["id"], dataset__project=project)
        cell = Cell.objects.filter(
            pk=run.result.get("cells", {}).get(str(run.dataset_id)),
            dataset_id=run.dataset_id,
            state="ok",
        ).first()
        return {
            "state": "completed"
            if run.state == "complete" and cell
            else "failed"
            if run.state in {"blocked", "complete"}
            else run.state,
            "error": run.error,
            "outputs": {"data": cell_output(cell)} if run.state == "complete" and cell else {},
        }
    if kind in {"data_check", "data_export"}:
        artifact = ResearchArtifact.objects.get(action=action)
        binding = {
            "kind": artifact.kind,
            "artifact": str(artifact.pk),
            "fingerprint": artifact.sha256,
            "path": artifact.metadata["source_path"],
        }
        if kind == "data_check":
            report = artifact.metadata["report"]
            passed = report["passed"]
            diagnostics = {
                "rows": report["rows"],
                "minimum_rows": report["minimum_rows"],
                "invalid_rows": report["invalid_rows"],
                "errors": [
                    {**error, "message": error["message"][:500]} for error in report["errors"][:3]
                ],
            }
            return {
                "state": "completed" if passed else "failed",
                "error": ""
                if passed
                else "Data did not meet the declared row contract: "
                + context_graph.canonical(diagnostics),
                "outputs": {"data": action.experiment_inputs["data"], "report": binding}
                if passed
                else {},
            }
        return {"state": "completed", "outputs": {"artifact": binding}}
    if kind == "deployment_check":
        try:
            validate_deployment(action, action.experiment_inputs["deployment"]["deployment"])
        except InputValidationError as exc:
            return {"state": "superseded", "outputs": {}, "error": str(exc)}
        return {"state": "completed", "outputs": result["outputs"]}
    if kind == "performance":
        run = DecisionPerformanceRun.objects.get(
            pk=result["id"], project=project, request_key=f"research:{action.pk}"
        )
        return {
            "state": run.state,
            "error": run.error,
            "outputs": {
                "performance": {
                    "kind": "performance",
                    "performance": str(run.pk),
                    "evaluation": str(run.evaluation_id),
                    "report": run.results,
                }
            }
            if run.state == "completed"
            else {},
        }
    return None


def published_cells(assignment):
    owners = [assignment.pk, *research_evidence.flows(assignment).values_list("pk", flat=True)]
    imports = ResearchAction.objects.filter(
        agent__assignment_id__in=owners,
        tool="platform",
        arguments__name="create_trace_dataset",
        result__native="trace_dataset",
    ).values_list("result__id", flat=True)
    return {
        identifier
        for result in DatasetImport.objects.filter(
            pk__in=list(imports), dataset__project=assignment.project, state="complete"
        ).values_list("result", flat=True)
        for identifier in result.get("cells", {}).values()
    }


def observe_serving(action):
    try:
        model = validate_deployment(action, action.arguments["deployment"])
    except InputValidationError as exc:
        return {"state": "superseded", "outputs": {}, "error": str(exc)}
    if action.arguments["operation"] == "stop":
        complete = serving_lease.closed(model) and not research_serving.model_pending(model)
        return {
            "state": "completed" if complete else "waiting",
            "outputs": {"receipt": {**action.experiment_inputs["deployment"], "kind": "retirement"}}
            if complete
            else {},
        }
    inference = InferenceRequest.objects.filter(
        project=action.agent.assignment.project,
        deployment=model,
        request_key=f"research:{action.pk}",
    ).first()
    if inference is None:
        return {"state": "unverified", "outputs": {}}
    return {
        "state": "completed" if inference.state == "succeeded" else inference.state,
        "error": inference.error_code,
        "outputs": {
            "response": {
                "kind": "response",
                "inference": str(inference.pk),
                "deployment": str(model.pk),
                "generation": str(model.deployment_generation),
                "result": inference.result,
            }
        }
        if inference.state == "succeeded"
        else {},
    }


def owned_work(assignment):
    actions = assignment.agents.values_list("actions__pk", flat=True)
    keys = [f"research:{key}" for key in actions if key]
    return (
        ConnectorSyncRun.objects.filter(
            credential__project=assignment.project, request_key__in=keys
        ),
        DatasetImport.objects.filter(
            dataset__project=assignment.project,
            inputs__research_action__in=[str(key) for key in actions if key],
        ),
        DecisionPerformanceRun.objects.filter(project=assignment.project, request_key__in=keys),
    )


def pending(assignment):
    syncs, landings, measurements = owned_work(assignment)
    return (
        syncs.filter(status__in=["queued", "running"]).exists()
        or landings.filter(state__in=["queued", "running"]).exists()
        or measurements.filter(state__in=["queued", "running", "stopping"]).exists()
    )


@transaction.atomic
def cancel(assignment):
    from overbae.services.datasets import operations

    syncs, landings, measurements = owned_work(assignment)
    # Import workers lock the receipt while publishing a page; cancellation wins
    # before any subsequent page can be fetched.
    list(syncs.select_for_update().values_list("pk", flat=True))
    syncs.filter(status__in=["queued", "running"]).update(status="cancelled")
    for landing in landings.filter(state__in=["queued", "running"]):
        operations.cancel(landing.dataset_id, only_landing=True)
    measurements.filter(state="queued").update(state="cancelled")
    measurements.filter(state="running").update(state="stopping")
