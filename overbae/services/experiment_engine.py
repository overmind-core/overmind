from django.db import transaction
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.services import (
    context_graph,
    experiment_assets,
    experiment_interfaces,
    experiment_operator,
    experiment_reports,
    research,
    research_evidence,
    research_telemetry,
)
from overbae.services.experiment_catalog import resolved

FINISHED = {"completed", "skipped", "failed", "cancelled"}


@transaction.atomic
def start(
    experiment,
    user,
    *,
    revision,
    request_key,
    budget,
    parameters=None,
    instructions="",
    controller=None,
    reuse_run=None,
    rerun_from=None,
    plan_fingerprint=None,
    execution_mandate=None,
    admission=None,
    operator=None,
):
    raise InputValidationError("Experiment execution has been retired")


def latest_nodes(scope):
    return {
        node.node: node
        for node in scope.nodes.select_related(
            "action__agent__assignment", "scope", "execution__assignment__project"
        ).order_by("attempt")
    }


@transaction.atomic
def retry(assignment, *, request_key):
    raise InputValidationError("Experiment execution has been retired")


def inputs_for(scope, node, receipts):
    inputs = {}
    if isinstance(node.get("config", {}).get("model"), dict):
        inputs.update(model_binding(scope.execution, node["config"]["model"]))
    for edge in sorted(
        scope.document["edges"],
        key=lambda edge: (
            edge["input"],
            edge["output"],
            receipts[edge["source"]].identity,
            context_graph.fingerprint(receipts[edge["source"]].outputs.get(edge["output"])),
        ),
    ):
        if edge["target"] != node["id"]:
            continue
        source = receipts[edge["source"]]
        binding = source.outputs.get(edge["output"])
        if not binding:
            if node["kind"] == "join" and source.state in {"completed", "skipped"}:
                continue
            raise InputValidationError("An upstream output is unavailable")
        if edge["input"] in resolved(node).many:
            inputs.setdefault(edge["input"], []).append(binding)
        else:
            inputs[edge["input"]] = binding
    return inputs


def retain(node, *, state, outputs=None, error=""):
    if state == "completed":
        document = node.scope.document
        definition = next(item for item in document["nodes"] if item["id"] == node.node)
        if definition.get("operation"):
            required = {
                edge["output"] for edge in document["edges"] if edge["source"] == node.node
            } | {
                ref["port"]
                for ref in document.get("outputs", {}).values()
                if ref["node"] == node.node
            }
            contract = experiment_interfaces.interface(definition)
            if contract is not None:
                required.update(
                    port
                    for port in contract["produces"]
                    if experiment_interfaces.output_formats(document, node.node, port)
                )
            missing = sorted(port for port in required if not (outputs or {}).get(port))
            if missing:
                state, outputs = "failed", {}
                error = "Operation did not register required outputs: " + ", ".join(missing)
            else:
                for port, binding in (outputs or {}).items():
                    expected = experiment_interfaces.output_formats(document, node.node, port)
                    supplied = experiment_interfaces.binding_format(binding)
                    if expected is not None and supplied not in expected:
                        state, outputs = "failed", {}
                        error = (
                            f"Output {port} has incompatible format {supplied}; expected {expected}"
                        )
                        break
    node.state, node.error = state, error
    if outputs is not None:
        node.outputs = outputs
    if state in FINISHED:
        node.completed_at = timezone.now()
        node.report = experiment_reports.build(node, state, error)
    node.save(update_fields=["state", "outputs", "error", "report", "completed_at"])
    if state in FINISHED:
        research_telemetry.node_retained(node)
        assignment = node.execution.assignment
        research.event(
            assignment,
            "flow_node",
            {
                "node": node.node,
                "scope": str(node.scope_id),
                "state": state,
                "attempt": node.attempt,
                "receipt": str(node.pk),
                **({"failure": node.report["failure"]["code"]} if "failure" in node.report else {}),
            },
        )
        if state == "failed":
            experiment_operator.notify(assignment)


def settle_stop(assignment):
    if not hasattr(assignment, "execution"):
        return
    assignment.execution.nodes.exclude(state__in=FINISHED).update(
        state="cancelled",
        error="Run stopped",
        completed_at=timezone.now(),
    )
    assignment.execution.scopes.filter(state="running").update(
        state="cancelled",
        error="Run stopped",
    )


def advance(identifier):
    return


def model_binding(execution, config):
    if config.get("asset"):
        asset = experiment_assets.get(execution.assignment.project, config["asset"], "candidate")
        if asset.fingerprint != config["fingerprint"]:
            raise InputValidationError("The pinned asset fingerprint changed")
        if asset.definition["kind"] == "checkpoint":
            binding = asset.definition["checkpoint"]
            if not research_evidence.verified_model(execution.assignment.project, binding):
                raise InputValidationError("The retained checkpoint is no longer verified")
            return {"model": {"kind": "model", **binding}}
        return {
            "model": {"kind": "model", "asset": str(asset.pk), "fingerprint": asset.fingerprint}
        }
    binding = {key: config[key] for key in ("model", "name", "instructions") if key in config}
    return {
        "model": {"kind": "model", **binding, "fingerprint": context_graph.fingerprint(binding)}
    }
