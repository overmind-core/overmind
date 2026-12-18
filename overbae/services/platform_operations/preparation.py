import hashlib
from typing import Literal

import duckdb
from django.db import transaction
from pydantic import Field

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import AgentAction, Cell, DatasetPipelineRun, Project
from overbae.services import context_graph, experiment_source, research_model_catalog
from overbae.services.agents import findings, product_comparisons, tasks, trace_payloads
from overbae.services.agents.contracts import NativeObservation
from overbae.services.agents.decisions import dispatch_authority
from overbae.services.datasets import (
    package_contract,
    partition_plans,
    paths,
    pipeline_packages,
    query_capacity,
    store,
    use,
    workbench,
)
from overbae.services.datasets import rows as dataset_rows
from overbae.services.platform_operations import lifecycle as native_lifecycle
from overbae.services.platform_operations.contracts import Arguments, CellID, Operation, Result
from overbae.services.platform_operations.records import cell_read, output_partitions, visible
from overbae.services.workshop_agent import reference

Consumer = Literal["decision_train", "decision_eval", "chat_train", "model_eval"]


class ConsumerContract(Arguments):
    consumer: Consumer
    cell: CellID | None = Field(
        default=None,
        description="Check this exact project version against the consumer. Model evaluation also checks reference-free single-completion grading against a frozen rubric.",
    )


class ConsumerFormat(Result):
    consumer: str
    format: dict
    checks: str
    shared: dict
    example: dict | None = None


def consumer_format(caller, args):
    guide = reference.contract(args.consumer)
    measured = {}
    if args.cell:
        cell = source(caller.project, args.cell, None)
        fit = cell.fit()
        measured = {
            "cell": str(cell.pk),
            "fingerprint": cell.fingerprint,
            "fit": fit,
            **(
                {
                    "comparison_partition": product_comparisons.comparison_partition(
                        caller.project, cell.pk
                    ),
                    "expected_output": use.generation_readiness(cell),
                    "criteria_eval": use.rubric_readiness(cell),
                }
                if args.consumer == "model_eval"
                else {}
            ),
        }
        if args.consumer in {"chat_train", "decision_train"}:
            measured["training_partition"] = training_partition(caller, cell)
    return {
        **measured,
        "consumer": args.consumer,
        "format": guide["consumer"],
        "checks": guide["checks"],
        "shared": {k: guide["shared"][k] for k in ("task_scope", "split", "readiness")},
        **({"example": guide["examples"][args.consumer]} if "examples" in guide else {}),
    }


def training_partition(caller, cell):
    result = {"eligible": True}
    try:
        use.require_training_partition(cell)
    except DatasetError as exc:
        result = {"eligible": False, "reason": str(exc)}
        target = use.train_instead(cell)
        if target is not None:
            result["train_instead"] = {"cell": str(target.pk), "fingerprint": target.fingerprint}
    members = (
        use.training_members(cell)
        .filter(cell_id__in=visible(caller, "cell").values("pk"))
        .select_related("cell", "plan")
        .order_by("plan_id")
    )
    members = list(members[:9])
    runs = (
        visible(caller, "transformation_run")
        .filter(
            output_id__in=[member.plan.source_cell_id for member in members],
            state="completed",
            mode="publish",
        )
        .order_by("output_id", "-created_at")
        .distinct("output_id")
    )
    publications = {}
    for run in runs.values("id", "output_id", "result"):
        steps = run["result"].get("steps") or []
        if steps:
            publications[run["output_id"]] = {
                "run": str(run["id"]),
                **{
                    key: steps[-1][key]
                    for key in ("consumer_check", "check_results")
                    if key in steps[-1]
                },
            }
    versions = [
        {
            "cell": str(member.cell_id),
            "fingerprint": member.cell.fingerprint,
            "rows": member.cell.rows,
            "partition": str(member.plan_id),
            "role": member.role,
            **(
                {"publication": publications[member.plan.source_cell_id]}
                if member.plan.source_cell_id in publications
                else {}
            ),
            **{
                k: member.plan.report[k]
                for k in ("counts", "groups", "overlap")
                if k in member.plan.report
            },
        }
        for member in members
    ]
    if supervision := use.decision_supervision(cell):
        result["supervision"] = supervision
    if roles := output_partitions(caller, {"artifact": [f"cell:{cell.pk}"]}):
        result["source_partitions"] = roles
    if capacity := research_model_catalog.training_context_fit(cell):
        result["model_context_fit"] = capacity
    if cell.stats:
        result["input_size"] = {
            k: cell.stats[k]
            for k in ("num_examples", "avg_input_chars", "avg_output_chars")
            if k in cell.stats
        }
        if cell.stats.get("max_token_length"):
            result["input_size"]["max_estimated_tokens"] = cell.stats["max_token_length"]
    if versions:
        result["training_versions"] = versions[:8]
        result["has_more"] = len(versions) > 8
    return result


def saved_consumer_format(caller, result):
    if not result.get("cell"):
        return result
    current = cell_read(caller, result)
    if "comparison_partition" in current:
        return {
            **current,
            "comparison_partition": product_comparisons.comparison_partition(
                caller.project, current["cell"]
            ),
        }
    if "training_partition" in current:
        cell = source(caller.project, result["cell"], result["fingerprint"])
        return {**current, "training_partition": training_partition(caller, cell)}
    return current


class Preparation(Arguments):
    source_cell: CellID
    source_fingerprint: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    python: str = Field(
        min_length=1,
        max_length=20000,
        examples=[pipeline_packages.STARTER_SCRIPT],
        description="Isolated Workshop script. Read JSONL from sys.argv[1], write JSONL to sys.argv[2]. Only rows written to sys.argv[2] appear in the result. Write small selected fields there for an inspectable preview. For each split or aggregate write _overmind_parent_rows with every contributing runtime row ID. Use _overmind_row_id when present, otherwise source_row. No network.",
    )
    output_schema: dict[str, package_contract.ColumnType] = Field(
        min_length=1, max_length=100, examples=[{"source_row": "integer", "label": "string"}]
    )
    public_columns: list[str] | None = Field(
        default=None,
        max_length=100,
        description="Exact ordered columns to publish and export. Workshop stores lineage separately. For a user-defined source_row, use _overmind_row_id or _overmind_parent_rows for lineage.",
    )
    validate_for: Consumer | None = Field(
        default=None,
        description="Check the transformed rows against a Workshop consumer format during this run. Omit for general data transformations.",
    )
    mode: Literal["preview", "publish"] = "preview"


class Planned(Result):
    plan: dict


class CellQuery(Arguments):
    cell: CellID
    fingerprint: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional assertion against this immutable version. The read returns its stored fingerprint.",
    )
    sql: str | None = Field(
        default=None,
        min_length=1,
        max_length=6000,
        description="One read-only SELECT over table t.",
        examples=["SELECT COUNT(*) AS rows FROM t"],
    )
    describe_column: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Inspect nested JSON keys and types in this column. Optional SQL selects the input rows and can alias the column. Returns sample and parseable row counts.",
    )
    shape_path: str = Field(
        default="",
        max_length=1024,
        pattern=r"^(?:/.*)?$",
        description="JSON Pointer into the sampled schema returned by describe_column. Array element schemas use /0. Large objects return child field names and types.",
    )
    field_offset: int = Field(
        default=0, ge=0, description="Offset into child fields of a large sampled schema."
    )
    limit: int = Field(default=10, ge=1, le=50)


class CellRows(Result):
    cell: str
    source_verified: bool = False
    fingerprint: str
    rows: list[dict]
    columns: list[str]
    has_more: bool
    omitted_values: list[dict] = Field(default_factory=list)
    read_omitted: str | None = None
    projection_notice: str | None = None


def source(project, identifier, fingerprint):
    cell = (
        Cell.objects.select_related("dataset")
        .filter(pk=identifier, dataset__project=project, state="ok")
        .first()
    )
    if cell is None or (fingerprint is not None and cell.fingerprint != fingerprint):
        raise InputValidationError("The source version or fingerprint is unavailable")
    if str(cell.pk) in context_graph.sealed(project):
        raise partition_plans.SealedHoldoutError("The source version is a sealed holdout")
    return cell


def query(caller, args):
    cell = source(caller.project, args.cell, args.fingerprint)
    if (args.shape_path and args.describe_column in (None, "*")) or (
        args.field_offset and args.sql and not args.describe_column
    ):
        raise InputValidationError(
            "Select a column with describe_column before inspecting its nested fields"
        )
    if args.sql is None and args.describe_column in (None, "*"):
        names = [{"name": c["name"], "type": c["type"]} for c in cell.columns]
        return {
            "cell": str(cell.pk),
            "fingerprint": cell.fingerprint,
            "columns": ["name", "type"],
            "rows": names[args.field_offset : args.field_offset + args.limit],
            "has_more": args.field_offset + args.limit < len(names),
        }
    sql = args.sql
    if args.describe_column is not None:
        if sql is None and args.describe_column not in {column["name"] for column in cell.columns}:
            raise InputValidationError("Choose a column on the selected dataset version")
        quoted = store.quote_identifier(args.describe_column)
        relation = f"({sql.strip().rstrip(';')}) selection" if sql else "t"
        sql = f"""
            WITH sampled AS (SELECT try_cast({quoted} AS JSON) AS value FROM {relation} LIMIT {args.limit}),
            schema AS (SELECT count(*) AS sampled_rows, count(value) AS json_rows, json_group_structure(value) AS root FROM sampled),
            selected AS (SELECT sampled_rows, json_rows, json_extract(root, ?) AS node FROM schema)
            SELECT sampled_rows, json_rows,
                CASE WHEN length(CAST(node AS VARCHAR)) <= 3000 THEN node END AS shape,
                CASE WHEN length(CAST(node AS VARCHAR)) > 3000 THEN (
                    SELECT list(struct_pack(field := key, type := CASE WHEN type='VARCHAR' THEN json_extract_string(value, '$') ELSE type END) ORDER BY id)
                    FROM (SELECT key, type, value, id FROM json_each(node) ORDER BY id LIMIT {args.limit + 1} OFFSET {args.field_offset})
                ) END AS fields
            FROM selected
        """
    try:
        dataset_rows.verify(cell)
        with duckdb.connect(config={"enable_external_access": False}) as parser:
            reads_source = args.sql is None or "t" in parser.get_table_names(args.sql)
        with query_capacity.admitted(caller.project.pk) as check:
            result = store.query(
                sql,
                limit=args.limit + 1,
                max_bytes=24576,
                max_columns=60,
                preview_large_results=True,
                execution_check=check,
                bindings=[args.shape_path or "$"] if args.describe_column else None,
                t=paths.cell_path(cell.dataset_id, cell.pk),
            )
    except (
        query_capacity.QueryCapacityBusyError,
        query_capacity.QueryCapacityUnavailableError,
    ) as error:
        raise InputValidationError(
            "Dataset inspection capacity is temporarily unavailable"
        ) from error
    except (dataset_rows.RowStoreError, OSError) as error:
        raise InputValidationError("Retained dataset bytes could not be verified") from error
    except (duckdb.CatalogException, duckdb.BinderException) as error:
        raise InputValidationError(
            f"{str(error).splitlines()[0][:180]} The source table is t. Read cell:{cell.pk} with resolve_resource for its columns and types."
        ) from error
    except (duckdb.Error, store.StoreError) as error:
        raise InputValidationError(str(error).splitlines()[0][:300]) from error
    if args.describe_column:
        for row in result["rows"]:
            fields = row.pop("fields", None)
            if fields:
                row.pop("shape", None)
                row["fields"] = [
                    {
                        **field,
                        "path": args.shape_path
                        + "/"
                        + field["field"].replace("~", "~0").replace("/", "~1"),
                    }
                    for field in fields[: args.limit]
                ]
                if len(fields) > args.limit:
                    row["next_field_offset"] = args.field_offset + args.limit
            elif row.get("shape") is None and args.shape_path:
                row["path"] = args.shape_path
        result["columns"] = list(result["rows"][0]) if result["rows"] else []
    notices = set()
    rows = trace_payloads.scrub(
        result["rows"][: args.limit], notices=notices, preserve_json_text=True
    )
    return {
        "cell": str(cell.pk),
        "fingerprint": cell.fingerprint,
        "source_verified": reads_source and not notices and not result.get("omitted_values"),
        "columns": result["columns"],
        "rows": rows,
        **(
            {
                "projection_notice": "Unparseable structured text was withheld in this query result. Select nested JSON fields before truncating text, or check validity and length on the source column."
            }
            if notices
            else {}
        ),
        "has_more": result.get("has_more", False) or len(result["rows"]) > args.limit,
        **(
            {
                "omitted_values": result["omitted_values"],
                "read_omitted": "Select the needed nested fields or a bounded text slice from t. The source version retains the complete values.",
            }
            if result.get("omitted_values")
            else {}
        ),
    }


def inspection_stamps(action, presented):
    from overbae.services.agents import receipts  # Receipt readers import this adapter.

    retained = action.result
    stamps = {}
    if receipts.confirms_observation(
        presented, {key: value for key, value in retained.items() if key != "source_verified"}
    ):
        stamps[f"action:{action.pk}"] = findings.read_stamp(action)
    if (
        not retained.get("source_verified")
        or presented.get("cell") != retained.get("cell")
        or presented.get("fingerprint") != retained.get("fingerprint")
        or not isinstance(presented.get("rows"), list)
        or not any(row and row in retained.get("rows", []) for row in presented["rows"])
    ):
        return stamps
    return {**stamps, f"cell:{retained['cell']}": retained["fingerprint"]}


def check_query(caller, action, request):
    from overbae.services import platform_operations  # The registry includes dataset queries.

    if not platform_operations.OPERATIONS["query_dataset_version"].allowed(caller):
        return findings.unavailable(
            "source_unavailable", "Dataset queries are outside the current read scope"
        )
    cell = source(caller.project, action.result["cell"], action.result["fingerprint"])
    dataset_rows.verify(cell)
    reference = f"action:{action.pk}"
    return findings.CheckedEvidence(
        status="accepted",
        outputs=[reference],
        source_stamps=[
            findings.SourceStamp(reference=reference, fingerprint=findings.read_stamp(action))
        ],
        measurements={"sample_rows": len(action.result.get("rows", []))},
    )


def archive(args, runtime):
    manifest = {
        "version": 1,
        "runtime": runtime,
        "steps": [
            {
                "id": "transform",
                "input": "source",
                "name": args.name,
                "entrypoint": "transform.py",
                "output_schema": args.output_schema,
                **(
                    {"public_columns": args.public_columns}
                    if args.public_columns is not None
                    else {}
                ),
                **({"consumer": args.validate_for} if args.validate_for else {}),
            }
        ],
    }
    return experiment_source.package_bytes({"transform.py": args.python}, manifest)


def propose(caller, args):
    task = caller.task
    cell = source(task.project, args.source_cell, args.source_fingerprint)
    runtime = pipeline_packages.runtime_id()
    data = archive(args, runtime)
    pipeline_packages.inspect_bytes(data)
    plan = {
        "source": str(cell.pk),
        "source_fingerprint": cell.fingerprint,
        "name": args.name,
        "mode": args.mode,
        "runtime": runtime,
        "package_sha256": hashlib.sha256(data).hexdigest(),
        "output_schema": args.output_schema,
        "python": args.python,
        **({"public_columns": args.public_columns} if args.public_columns is not None else {}),
        **({"validate_for": args.validate_for} if args.validate_for else {}),
    }
    plan["fingerprint"] = context_graph.fingerprint(plan)
    return {"plan": plan}


def stage(caller, args):
    task, action = caller.task, caller.action
    with transaction.atomic():
        Project.objects.lock(task.project_id)
        tasks.require_active(task)
        if task.version != action.run.packet["version"]:
            raise InputValidationError("The assignment changed before package staging")
        plan = propose(caller, args)["plan"]
        data = archive(args, plan["runtime"])
        identity = {
            "sha256": plan["package_sha256"],
            "size": len(data),
            "plan": plan["fingerprint"],
        }
        action.refresh_from_db()
        previous = action.retained.get("package_staging")
        if previous and any(previous.get(key) != value for key, value in identity.items()):
            raise InputValidationError("The staged package identity cannot change")
        action.retained = {**action.retained, "package_staging": {**identity, "state": "pending"}}
        action.save(update_fields=["retained"])
    retained = pipeline_packages.stage(task.project, data, identity=action.pk)
    with transaction.atomic():
        Project.objects.lock(task.project_id)
        action.refresh_from_db()
        action.retained = {
            **action.retained,
            "package_staging": {**identity, **retained, "state": "verified"},
        }
        action.save(update_fields=["retained"])


def start(action):
    task = action.run.task
    tasks.require_active(task)
    if (
        task.grant.get("operations") is not None
        and action.operation not in task.grant["operations"]
    ):
        raise InputValidationError("Preparation authority has ended")
    plan = action.result["plan"]
    args = Preparation.model_validate(action.arguments["validated_parameters"])
    cell = source(task.project, plan["source"], plan["source_fingerprint"])
    data = archive(args, plan["runtime"])
    if hashlib.sha256(data).hexdigest() != plan["package_sha256"]:
        raise InputValidationError("The package differs from the approved plan")
    retained = action.retained.get("package_staging", {})
    if retained.get("state") != "verified" or retained.get("plan") != plan["fingerprint"]:
        raise InputValidationError("The package has not completed storage staging")
    bundle = pipeline_packages.register(
        task.project, task.created_by, data, retained, source_cells=[str(cell.pk)], author=action
    )
    key = f"agent-preparation:{action.pk}"
    recipe = workbench.save_pipeline(
        task.project,
        task.created_by,
        name=args.name,
        request_key=key,
        package=bundle.pk,
        dataset=cell.dataset,
    )
    run = workbench.submit(
        cell.dataset,
        task.created_by,
        source_cell=cell.pk,
        source_fingerprint=cell.fingerprint,
        pipeline=recipe.pk,
        request_key=key,
        name=args.name,
        mode=args.mode,
        context={"agent_action": str(action.pk)},
    )
    action.result = {**action.result, "state": "submitted", "run": str(run.pk)}
    action.save(update_fields=["result"])


def require_owner(run, identifier):
    action = (
        AgentAction.objects.select_related("run__task")
        .filter(
            dispatch_authority(),
            pk=identifier,
            operation="prepare_dataset",
            result__run=str(run.pk),
            run__task__project_id=run.dataset.project_id,
        )
        .first()
    )
    if action is None:
        raise DatasetError("Preparation approval unavailable", code="permission_denied")
    task = action.run.task
    native_lifecycle.require_authority(
        action, {"kind": "transformation_run", "id": str(run.pk), "request_key": run.request_key}
    )
    if (
        task.grant.get("operations") is not None
        and action.operation not in task.grant["operations"]
    ):
        raise DatasetError("Preparation authority has ended", code="permission_denied")
    source(task.project, run.source_id, run.source_fingerprint)


def owned_preparation(action):
    return DatasetPipelineRun.objects.select_related("output", "source", "pipeline__package").get(
        pk=action.result["run"],
        dataset__project_id=action.run.task.project_id,
        request_key=f"agent-preparation:{action.pk}",
    )


def settle(action):
    return observe_preparation(action, owned_preparation(action))


def observe_preparation(action, run):
    if run.state == "cancelled":
        return NativeObservation(
            state="cancelled", cancellation_acknowledged=True, result={"state": "cancelled"}
        )
    if run.state not in {"failed", "cancelled", "completed"}:
        return NativeObservation(state="running")
    result = {**action.result, "state": run.state}
    if run.state == "completed":
        if run.output_id and run.mode == "publish":
            result.update(
                cell=str(run.output_id),
                fingerprint=run.output.fingerprint,
                rows=run.output.rows,
                fit=run.output.fit(),
            )
        result["steps"] = [
            {
                k: s[k]
                for k in (
                    "name",
                    "state",
                    "input_rows",
                    "output_rows",
                    "output_fingerprint",
                    "consumer_check",
                )
                if k in s
            }
            for s in run.result.get("steps", [])
        ]
    else:
        result["error"] = run.error
    return NativeObservation(
        state="succeeded" if run.state == "completed" else "failed", result=result
    )


def cancel(action):
    workbench.cancel_run(action.run.task.project, action.result["run"])
    return settle(action)


def check_acceptance(caller, action, request):
    run = owned_preparation(action)
    return check_preparation(caller, action, request, run, observe_preparation(action, run))


def check_preparation(caller, action, request, run, observed):
    if not visible(caller, "pipeline_run").filter(pk=run.pk).exists():
        return findings.unavailable(
            "output_unavailable", "The preparation execution is unavailable"
        )
    plan = action.result["plan"]
    source_stamps = findings.cell_stamps(
        caller, [{"cell": plan["source"], "fingerprint": plan["source_fingerprint"]}]
    )
    result = observed.result
    evidence = outputs(result)
    stamps = dict(source_stamps)
    if evidence.get("artifact"):
        if result.get("fingerprint") != action.result.get("fingerprint"):
            return findings.unavailable("changed_output", "The retained publication changed")
        stamps.update(
            findings.cell_stamps(
                caller,
                [result],
                references=request.references
                if request.validator == "artifact.retained.v1"
                else (),
            )
        )
    return findings.completed_native(
        caller,
        action,
        request,
        observed,
        evidence,
        stamps=stamps,
        identity=preparation_identity(run),
    )


def saved_preparation(caller, result):
    plan = result.get("plan", {})
    if plan.get("mode") != "preview" or result.get("state") != "completed":
        return result
    run = (
        visible(caller, "pipeline_run")
        .filter(
            pk=result["run"],
            mode="preview",
            state="completed",
            source_id=plan["source"],
            source_fingerprint=plan["source_fingerprint"],
        )
        .values_list("result", flat=True)
        .first()
    )
    if run is None:
        return {"unavailable": True}
    steps = run.get("steps", [])
    sample = steps[-1].get("sample") if steps else None
    if not isinstance(sample, list):
        return result
    projected = {**result, "preview_rows": trace_payloads.scrub(sample, preserve_json_text=True)}
    if not sample:
        projected["preview_notice"] = (
            "The script wrote zero output rows. For a preview write selected fields as JSONL to sys.argv[2]. Print writes to the process log."
            if steps[-1].get("output_rows") == 0
            else "No output row fit the saved sample. Preview a projection with smaller field values."
        )
    return projected


def outputs(result):
    if result.get("state") != "completed":
        return {}
    refs = {"execution": [f"pipeline_run:{result['run']}"]}
    if cell := result.get("cell"):
        refs["artifact"] = [f"cell:{cell}"]
    return refs


def native_identity(action):
    return preparation_identity(owned_preparation(action))


def preparation_identity(run):
    return [
        native_lifecycle.reference(
            "transformation_run",
            run,
            {
                "dataset": run.dataset_id,
                "source": run.source_id,
                "source_fingerprint": run.source_fingerprint,
                "mode": run.mode,
                "specification": run.specification,
                "pipeline": run.pipeline_id,
                "package": {
                    "id": run.pipeline.package_id,
                    "checksum": run.pipeline.package.sha256,
                    "manifest": run.pipeline.package.manifest,
                }
                if run.pipeline_id and run.pipeline.package_id
                else None,
                "steps": run.pipeline.steps if run.pipeline_id else None,
            },
            request_key=run.request_key,
        )
    ]


def inspect_output(caller, action, reference):
    run = owned_preparation(action)
    if (
        reference != f"pipeline_run:{run.pk}"
        or not visible(caller, "pipeline_run").filter(pk=run.pk).exists()
    ):
        raise InputValidationError(
            "Select a visible preparation execution; inspect dataset rows with query_dataset_version"
        )
    observed = observe_preparation(action, run)
    selection = findings.OutputSelection(
        validator="execution.completed.v1", references=[reference], validity="revalidate"
    )
    checked = check_preparation(caller, action, selection, run, observed)
    return findings.inspected_output(
        reference,
        checked,
        {
            "run": str(run.pk),
            "state": observed.result.get("state"),
            "mode": run.mode,
            "source": str(run.source_id),
            "source_fingerprint": run.source_fingerprint,
            "package": {"id": str(run.pipeline.package_id), "checksum": run.pipeline.package.sha256}
            if run.pipeline_id and run.pipeline.package_id
            else None,
            "steps": observed.result.get("steps", []),
            "output": {
                key: observed.result[key]
                for key in ("cell", "fingerprint", "rows", "fit")
                if key in observed.result
            },
        },
    )


OPERATIONS = (
    Operation(
        "inspect_dataset_contract",
        "Read the shared Workshop row format, supervision and validation contract for chat training, native decision training, or evaluation before preparing a dataset. Format examples describe structure only.",
        ConsumerContract,
        consumer_format,
        ConsumerFormat,
        project_saved_read=saved_consumer_format,
        workspace_source=lambda caller, action: saved_consumer_format(caller, action.result),
        receipt_fields=(
            "cell",
            "fingerprint",
            "fit",
            "training_partition",
            "expected_output",
            "comparison_partition",
            "criteria_eval",
            "consumer",
            "format",
            "checks",
            "shared",
            "example",
        ),
        evidence_fields=("consumer", "example"),
    ),
    Operation(
        "query_dataset_version",
        "List the column names and types by supplying just the cell. Drill into large nested schemas with describe_column and a returned shape_path, or compute SQL aggregates and select exact values on an immutable dataset version. Sealed holdouts are restricted.",
        CellQuery,
        query,
        CellRows,
        acceptance_validators=("receipt.read.v1",),
        check_acceptance=check_query,
        inspection_stamps=inspection_stamps,
        project_saved_read=cell_read,
        workspace_source=lambda caller, action: cell_read(caller, action.result),
        receipt_fields=(
            "cell",
            "fingerprint",
            "columns",
            "has_more",
            "omitted_values",
            "read_omitted",
            "projection_notice",
        ),
        receipt_collection="rows",
        remote_read=True,
    ),
    Operation(
        "prepare_dataset",
        "Transform pinned source rows into training examples, evaluation cases or other dataset shapes in the isolated Data Workshop runner. Supply public_columns for an exact ordered table, including exports. Preview or publish with source lineage. For chat training emit messages ending in a verified assistant target and the original tools when needed. For native decisions emit a decision record with verified targets. Derive synthetic variants only from training parents. Use inspect_dataset_contract for the exact consumer row format and validation checks.",
        Preparation,
        propose,
        Planned,
        "propose",
        "bot",
        stage_action=stage,
        start_action=start,
        execution="async",
        native_identity=native_identity,
        acceptance_validators=("artifact.retained.v1", "execution.completed.v1"),
        check_acceptance=check_acceptance,
        inspect_output=inspect_output,
        cancellation="cooperative",
        artifact_fields=("cell", "state", "run"),
        output_kinds=("artifact", "execution"),
        outputs=outputs,
        project_saved_read=saved_preparation,
        receipt_fields=(
            "state",
            "source",
            "cell",
            "fingerprint",
            "rows",
            "fit",
            "steps",
            "error",
            "preview_notice",
        ),
        receipt_collection="preview_rows",
        settle_action=settle,
        completion_event=True,
        cancel_action=cancel,
    ),
)
