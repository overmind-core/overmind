from uuid import UUID

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db.models import Value
from django.utils import timezone
from pydantic import Field

from overbae.core.errors import InputValidationError, SourceReadError
from overbae.models import AgentAction
from overbae.services import context_graph, graph_members, otel_collector
from overbae.services.agents import findings, observations, receipts, trace_payloads
from overbae.services.datasets import rows
from overbae.services.platform_operations import records
from overbae.services.platform_operations.catalogue import encoded_at
from overbae.services.platform_operations.contracts import ActionID, Arguments, Operation, Result
from overbae.services.platform_operations.discovery import visible_page


def bind_source(caller, reference):
    from overbae.services.platform_operations import OPERATIONS  # The registry owns source readers.

    reference = context_graph.canonical_record_reference(reference)
    kind = reference.partition(":")[0]
    owner = next((op for op in OPERATIONS.values() if kind in op.source_kinds), None)
    try:
        if kind == "cell" and OPERATIONS["query_dataset_version"].allowed(caller):
            from overbae.services.platform_operations import (
                preparation,
            )  # Dataset readers use receipt bindings.

            cell = preparation.source(caller.project, UUID(reference.partition(":")[2]), None)
            return {
                "reference": f"cell:{cell.pk}",
                "fingerprint": cell.fingerprint,
                "readback": {
                    "operation": "query_dataset_version",
                    "parameters": {"cell": str(cell.pk), "fingerprint": cell.fingerprint},
                },
                "related": [f"dataset:{cell.dataset_id}"],
            }
        if owner is None or not owner.allowed(caller):
            raise InputValidationError("Source binding is unavailable to this task")
        return owner.bind_source(caller, reference)
    except otel_collector.CollectorError as error:
        raise SourceReadError(str(error), retryable=error.retryable) from error
    except InputValidationError:
        raise
    except (ValidationError, ValueError) as error:
        raise InputValidationError("Source binding is not a valid typed reference") from error


def bind_receipt(caller, reference):
    action = receipts.readable(caller, UUID(reference.partition(":")[2]))
    receipt_details(caller, Receipt(action=action.pk, limit=1), action)
    return {
        "reference": reference,
        "readback": {"operation": "inspect_receipt", "parameters": {"action": str(action.pk)}},
        "related": [],
    }


class Resource(Arguments):
    reference: str = Field(
        min_length=3,
        max_length=255,
        description="Use a project record UUID or a typed reference, such as research_artifact:UUID or cell:UUID. Inspect collector trace IDs with inspect_trace_evidence.",
    )
    offset: int = Field(default=0, ge=0)


class Receipt(Arguments):
    action: ActionID
    output_reference: findings.Reference | None = Field(
        default=None,
        description="Inspect a native output by typed reference. For a fragment use value_path and value_offset. Nondefault offset/limit page the output JSON by character.",
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=25, ge=1, le=100)
    value_path: str | None = Field(
        default=None,
        max_length=600,
        description="Field name or JSON Pointer inside the visible page or shared outputs, e.g. /rows/0/input or /outputs/artifact/0. An empty pointer reads the full visible selection.",
    )
    value_offset: int = Field(
        default=0, ge=0, description="Character offset in the selected JSON value."
    )


def inspect_receipt(caller, args):
    action = receipts.readable(caller, args.action)
    return receipt_details(caller, args, action, retain_for=caller.action)


def pin_receipt(caller, identifier):
    from overbae.services.platform_operations import OPERATIONS  # The registry includes readers.

    action = receipts.readable(caller, identifier)
    hops = []
    while action.operation == "inspect_receipt":
        if str(action.pk) in {item["id"] for item in hops} or not action.result.get("id"):
            raise InputValidationError("The receipt chain is unavailable")
        hops.append({"id": str(action.pk), "fingerprint": findings.read_stamp(action)})
        action = receipts.readable(caller, action.result["id"])
    operation = OPERATIONS.get(action.operation)
    if (
        action.state != "succeeded"
        or not operation
        or not operation.allowed(caller)
        or operation.effect != "read"
        or not operation.workspace_source
    ):
        raise InputValidationError(
            "This receipt has no durable source reader. Select a pinned dataset version or artifact."
        )
    saved = operation.workspace_source(caller, action)
    if saved.get("unavailable") or not receipts.confirms_observation(saved, action.result):
        raise InputValidationError("The receipt's sources changed or are unavailable")
    return {
        "id": str(action.pk),
        "operation": operation.name,
        "fingerprint": findings.read_stamp(action),
        "hops": hops,
        "value_fingerprint": context_graph.fingerprint(trace_payloads.scrub(action.result)),
    }


def validate_pinned_receipt(caller, pin):
    from overbae.services.platform_operations import OPERATIONS  # The registry includes readers.

    operation = OPERATIONS.get(pin["operation"])
    if (
        not operation
        or not operation.allowed(caller)
        or not operation.workspace_source
        or operation.effect != "read"
    ):
        raise InputValidationError("The pinned source reader is unavailable")
    snapshot = receipts.current_projection.get()
    if snapshot is not None:
        key = (
            caller.project.pk,
            caller.task and caller.task.pk,
            caller.as_of,
            context_graph.fingerprint(pin),
        )
        if key in snapshot:
            return snapshot[key]
    action = None
    for item in [*pin["hops"], pin]:
        action = AgentAction.objects.filter(
            pk=item["id"], run__task__project=caller.project, state="succeeded"
        ).first()
        if action is None or findings.read_stamp(action) != item["fingerprint"]:
            raise InputValidationError("The pinned receipt changed or is unavailable")
    saved = operation.workspace_source(caller, action)
    value = trace_payloads.scrub(action.result)
    if (
        saved.get("unavailable")
        or not receipts.confirms_observation(saved, action.result)
        or context_graph.fingerprint(value) != pin["value_fingerprint"]
    ):
        raise InputValidationError("The pinned receipt sources changed or are unavailable")
    if snapshot is not None:
        snapshot[key] = value
    return value


def inspection_stamps(inspection, presented):
    from overbae.services import platform_operations  # The registry includes this reader.

    proof = inspection.retained.get("output_inspection")
    if proof:
        return (
            {proof["reference"]: proof["fingerprint"]}
            if presented.get("page") == proof["projection"]
            and presented.get("inspection")
            == {"reference": proof["reference"], "fingerprint": proof["fingerprint"]}
            and presented.get("id") == proof["origin"]
            else {}
        )
    if not isinstance(presented.get("page"), dict) or presented.get("value") is not None:
        return {}
    origin = AgentAction.objects.filter(
        pk=inspection.result.get("id"),
        run__task__project_id=inspection.run.task.project_id,
        state="succeeded",
    ).first()
    if origin is None or origin.operation == "inspect_receipt":
        return {}
    operation = platform_operations.OPERATIONS.get(origin.operation)
    if operation and operation.inspection_stamps:
        return operation.inspection_stamps(origin, presented["page"])
    return {}


def shared_receipt_outputs(caller, action):
    from overbae.services.platform_operations import (
        OPERATIONS,
    )  # The registry includes this reader.

    operation = OPERATIONS.get(action.operation)
    if caller.task and operation is None:
        names = caller.task.grant.get("operations")
        if names is not None and action.operation not in names:
            raise InputValidationError("The originating operation is unavailable")
    if (
        caller.task
        and operation
        and operation.start_action
        and action.run.task_id != caller.task.pk
        and action.state == "succeeded"
        and action.run.task.grant.get("deliverable") in {"proposal", "launch"}
    ):
        kind = action.run.task.grant["deliverable"]
        findings.require_read_scope(caller, action)
        checked = findings.check_operation(
            caller,
            operation,
            action,
            findings.OutputSelection(
                validator=findings.DEFAULT_VALIDATORS[kind], validity="pinned_snapshot"
            ),
        )
        if checked.status == "accepted":
            for reference in checked.outputs:
                receipts.require_output(caller.task, action.pk, reference)
            return {kind: checked.outputs}
    shared_preview = (
        action.operation == "prepare_dataset"
        and action.result.get("state") == "completed"
        and action.result.get("plan", {}).get("mode") == "preview"
        and OPERATIONS["query_dataset_version"].allowed(caller)
    )
    if (
        shared_preview
        and caller.task
        and (names := caller.task.grant.get("operations")) is not None
    ):
        shared_preview = action.operation in names
    if caller.task and operation and not shared_preview:
        if (
            action.state == "succeeded"
            and operation.outputs
            and action.run.task_id != caller.task.pk
            and any(operation.outputs(action.result).values())
        ):
            outputs = records.shared_action_outputs(caller, operation, action)
            if not outputs:
                raise InputValidationError("The originating outputs are unavailable")
            return outputs
        if not operation.allowed(caller):
            raise InputValidationError("The originating operation is unavailable")
    return None


def receipt_details(caller, args, action, *, retain_for=None):
    # An inspection is a handle. Every hop must still be readable by the current caller.
    retained = action.retained.get("output_inspection") if not args.output_reference else None
    saved_inspection = action.result if retained else None
    seen = set()
    while action.state == "succeeded" and action.operation == "inspect_receipt":
        origin = action.result.get("id")
        if not origin or action.pk in seen:
            raise InputValidationError("The originating receipt is unavailable")
        seen.add(action.pk)
        action = receipts.readable(caller, origin)
    if args.output_reference or retained:
        from overbae.services import platform_operations  # The registry includes this reader.

        operation = platform_operations.OPERATIONS.get(action.operation)
        if operation is None or operation.inspect_output is None:
            raise InputValidationError(
                "This receipt does not support substantive output inspection"
            )
        findings.require_read_scope(caller, action)
        reference = args.output_reference or retained["reference"]
        receipts.require_output(caller.task, action.pk, reference)
        try:
            inspected = operation.inspect_output(caller, action, reference)
        except (ObjectDoesNotExist, rows.RowStoreError, OSError) as error:
            raise InputValidationError("The selected output is unavailable") from error
        if retained and inspected.model_dump(mode="json") != {
            key: retained[key] for key in ("reference", "fingerprint", "projection")
        }:
            raise InputValidationError("The previously inspected output changed")
        full = {
            "id": str(action.pk),
            "reference": inspected.reference,
            "operation": action.operation,
            "task": str(action.run.task_id),
            "observed_at": saved_inspection["observed_at"]
            if retained
            else timezone.now().isoformat(),
            "state": action.state,
            "inspection": inspected.model_dump(exclude={"projection"}),
            "page": inspected.projection,
        }
        if args.value_path is None and (args.offset or args.limit != 25):
            args = args.model_copy(
                update={"value_path": "", "value_offset": args.value_offset or args.offset}
            )
        result = project_value(
            full, args, width=args.limit if args.limit != 25 else observations.PACKET_BYTES
        )
        if retain_for:
            retain_for.retained = {
                **retain_for.retained,
                "output_inspection": {"origin": result["id"], **inspected.model_dump(mode="json")},
            }
            retain_for.save(update_fields=["retained"])
        return result
    if action.state == "succeeded" and action.operation == "finish":
        producer = action.run.task
        if caller.task and not receipts.shareable_result(producer, caller.task):
            raise InputValidationError("The completion evidence is unavailable")
        return project_value(
            {
                "id": str(action.pk),
                "operation": action.operation,
                "task": str(producer.pk),
                "observed_at": action.created_at.isoformat(),
                "state": action.state,
                "page": {
                    key: action.result[key]
                    for key in (
                        "summary",
                        "evidence",
                        "outputs",
                        "acceptances",
                        "completion",
                        "limitations",
                    )
                    if key in action.result
                },
            },
            args,
        )
    # Stored outputs can acquire stricter exposure. Reopen the owner's resource for contents.
    result = {
        "id": str(action.pk),
        "operation": action.operation,
        "task": str(action.run.task_id),
        "observed_at": action.created_at.isoformat(),
        "state": action.state,
    }
    if action.retained.get("fingerprint") and action.operation == "inspect_signals":
        ids = action.retained["trace_ids"]
        end = args.offset + args.limit
        result.update(
            trace_ids=ids[args.offset : end],
            total=len(ids),
            next_offset=end if end < len(ids) else None,
            fingerprint=action.retained["fingerprint"],
        )
    from overbae.services import platform_operations  # Registry includes this reader.

    operation = platform_operations.OPERATIONS.get(action.operation)
    outputs = shared_receipt_outputs(caller, action)
    if (
        outputs is None
        and operation
        and operation.outputs
        and action.state == "succeeded"
        and (args.value_path == "/outputs" or (args.value_path or "").startswith("/outputs/"))
    ):
        outputs = records.shared_action_outputs(caller, operation, action)
        if not outputs:
            raise InputValidationError("The originating outputs are unavailable")
    if outputs is not None:
        result["outputs"] = outputs
        if "proposal" in outputs:
            result["page"] = {"state": "proposed", "fingerprint": action.retained["proposal_stamp"]}
        if partitions := records.output_partitions(caller, outputs):
            result["partitions"] = partitions
        if (cell := action.result.get("cell")) and f"cell:{cell}" in outputs.get("artifact", ()):
            result["resource"] = f"cell:{cell}"
        return project_value(result, args, field="outputs")
    saved = action.result
    if native := receipts.native_execution(action):
        result["native_execution"] = native
    if action.state == "failed":
        result["page"] = receipts.diagnostics(action)
        return project_value(result, args)
    if (
        operation
        and operation.project_saved_read
        and action.operation not in {"discover", "read_project_records"}
    ):
        saved = operation.reopen(caller, saved)
        if saved.get("unavailable"):
            raise InputValidationError("The originating source is unavailable")
    if operation and (page := operation.receipt(saved, args.offset, args.limit)):
        result["page"] = page
    if action.operation == "read_project_records":
        result["page"] = records.reopen(caller, action.result, args.offset, args.limit)
    if action.operation == "resolve_resource":
        params = action.arguments.get(
            "validated_parameters", action.arguments.get("parameters", {})
        )
        if params and params.get("reference"):
            result["current_resource"] = resolve(
                caller, Resource(reference=params["reference"], offset=args.offset)
            )
    if action.operation == "discover":
        if action.result.get("collection"):
            page = observations.discovery_index(action.result, offset=args.offset, limit=args.limit)
            result.update(visible_page(caller, page))
        else:
            result.update(observations.discovery_index(visible_page(caller, action.result)))
    if caller.task and (contract := findings.BY_OPERATION.get(action.operation)):
        finding = contract.inspect(action, caller.task)
        if finding is not None:
            result[contract.receipt_field] = finding
    if cell := action.result.get("cell"):
        result["resource"] = f"cell:{cell}"
    return project_value(result, args)


def project_value(result, args, *, width=observations.PACKET_BYTES, field=None):
    if args.value_path is not None:
        path = args.value_path
        field = field or ("page" if "page" in result else "current_resource")
        if field not in result:
            raise InputValidationError("This receipt has no readable data page")
        page = result.pop(field)
        # Accept pointers copied from the visible envelope as well as page-relative pointers.
        prefix = f"/{field}"
        if (path == prefix or path.startswith(prefix + "/")) and not (
            isinstance(page, dict) and field in page
        ):
            path = path[len(prefix) :]
        if path and not path.startswith("/") and isinstance(page, dict) and path in page:
            path = "/" + path.replace("~", "~0").replace("/", "~1")
        encoded = encoded_at(page, path)
        end = args.value_offset + width
        result.update(
            value_path=args.value_path,
            value_offset=args.value_offset,
            value_chunk=encoded[args.value_offset : end],
            next_value_offset=end if end < len(encoded) else None,
        )
    elif args.value_offset:
        raise InputValidationError("A value offset requires a value path")
    return result


def consumer_contract(node, caller):
    from overbae.services.platform_operations import OPERATIONS  # Registry includes this reader.

    if not node["reference"].startswith("cell:") or node["exposure"] != "metadata":
        return {}
    facts = node["facts"]
    report = facts.get("intent_report")
    if not isinstance(report, dict):
        return {}
    fit = {
        consumer: {k: shape[k] for k in ("ok", "format", "reason") if k in shape}
        for consumer, shape in report.items()
        if consumer in {"train", "eval"} and isinstance(shape, dict)
    }
    result = {"consumer_fit": fit}
    if (
        any(shape.get("ok") is False for shape in fit.values())
        and facts.get("fingerprint")
        and OPERATIONS["prepare_dataset"].allowed(caller)
    ):
        result["preparation"] = {
            "operation": "prepare_dataset",
            "source_cell": node["reference"].removeprefix("cell:"),
            "source_fingerprint": facts["fingerprint"],
        }
    return result


def resolve_member(caller, reference):
    from overbae.services.platform_operations import OPERATIONS  # Registry includes this reader.

    return graph_members.resolve(
        caller.project,
        reference,
        grading_definition=OPERATIONS["inspect_evaluation_set"].allowed(caller),
    )


def reopen_resource(caller, result):
    if records.artifact_page(caller, result) != result:
        return {"unavailable": True}
    for node in result["nodes"]:
        if (
            "input_manifest" in node
            and graph_members.comparison_manifest(caller.project, node["reference"])
            != node["input_manifest"]
        ):
            return {"unavailable": True}
    ref = next(
        (
            n["reference"]
            for n in result["nodes"]
            if n["reference"].partition(":")[0] in graph_members.PARENTS
        ),
        None,
    )
    if ref:
        try:
            current = resolve_member(caller, ref)
        except InputValidationError:
            return {"unavailable": True}
        if current != result:
            return {"unavailable": True}
    return result


def resolve(caller, args):

    reference = records.resource_reference(caller, args.reference)
    kind, separator, identifier = reference.partition(":")
    if kind in graph_members.PARENTS:
        page = resolve_member(caller, reference)
        return page if not args.offset else {"nodes": [], "edges": [], "next_offset": None}
    if kind not in context_graph.BY_KIND or not separator:
        try:
            pk = UUID(identifier if separator else args.reference)
        except ValueError as error:
            raise InputValidationError(
                "Use a project UUID or a typed record reference; collector trace IDs use inspect_trace_evidence"
            ) from error
        lookups = []
        for source in context_graph.SOURCES:
            model, _, query = context_graph.source_rows(source, caller.project)
            if source.kind == "agent_artifact":
                query = records.visible(caller, source.kind, identifiers=[pk])
            if model._meta.pk.get_internal_type() == "UUIDField":
                lookups.append(
                    query.filter(pk=pk)
                    .order_by()
                    .annotate(ref_kind=Value(source.kind))
                    .values_list("ref_kind", flat=True)
                )
        matches = list(lookups[0].union(*lookups[1:]))
        if not matches:
            raise InputValidationError("No accessible project record has that UUID")
        if len(matches) > 1:
            raise InputValidationError("Specify the record kind: " + ", ".join(sorted(matches)))
        reference = f"{matches[0]}:{pk}"
    if (
        reference.startswith("agent_artifact:")
        and not records.visible(
            caller, "agent_artifact", identifiers=[reference.partition(":")[2]]
        ).exists()
    ):
        raise InputValidationError("The artifact is unavailable")
    page = context_graph.inspect(
        caller.project, roots=[reference], offset=args.offset, limit=30, purpose="workshop"
    )
    page = records.artifact_page(caller, page)
    return {
        "nodes": [
            {
                **{
                    key: n[key]
                    for key in ("reference", "fingerprint", "exposure", "label", "authority")
                },
                **(
                    {
                        key: n["facts"][field]
                        for key, field in (
                            ("content_fingerprint", "fingerprint"),
                            ("rows", "rows"),
                            ("columns", "columns"),
                            ("input_fingerprint", "input_fingerprint"),
                        )
                        if field in n["facts"]
                    }
                    if n["reference"].startswith("cell:") and n["exposure"] == "metadata"
                    else {}
                ),
                **(
                    {"input_manifest": graph_members.comparison_manifest(caller.project, reference)}
                    if n["reference"] == reference and reference.startswith("native_evaluation:")
                    else {}
                ),
                **graph_members.navigation(n["reference"]),
                **consumer_contract(n, caller),
                **(
                    {
                        "size_bytes": n["facts"].get("size"),
                        "sha256": n["facts"].get("sha256"),
                        "title": n["facts"].get("title"),
                        "format": (n["facts"].get("metadata") or {}).get("format"),
                    }
                    if n["reference"].startswith(("research_artifact:", "agent_artifact:"))
                    and n["exposure"] == "metadata"
                    else {}
                ),
            }
            for n in page["nodes"]
        ],
        "edges": [
            {key: e[key] for key in ("source", "target", "relationship", "evidence")}
            for e in page["edges"]
        ],
        "next_offset": page["next_offset"],
    }


class ResourcePage(Result):
    nodes: list[dict]
    edges: list[dict]
    next_offset: int | None = None


class ActionReceipt(Result):
    id: str
    operation: str
    state: str


OPERATIONS = (
    Operation(
        "inspect_receipt",
        "Resolve a retained action by ID, including exact members of a signal selection.",
        Receipt,
        inspect_receipt,
        ActionReceipt,
        source_kinds=("action",),
        bind_source=bind_receipt,
        inspection_stamps=inspection_stamps,
    ),
    Operation(
        "resolve_resource",
        "Resolve a project record by UUID or typed reference. Returns artifact format, size and checksum, dataset version metadata, record authority and the evidence for each relationship.",
        Resource,
        resolve,
        ResourcePage,
        project_saved_read=reopen_resource,
    ),
)
