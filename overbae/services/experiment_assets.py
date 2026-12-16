import hashlib
import io
import json
import zipfile
from dataclasses import asdict
from pathlib import Path

from django.db import transaction
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.exceptions import ValidationError as SchemaValidationError
from pydantic import ValidationError

from overbae.core import model_registry
from overbae.core.errors import InputValidationError
from overbae.models import EvalSet, ExperimentAsset, Project
from overbae.services import context_graph, model_catalog, research_evidence
from overbae.services.datasets import package_contract
from overbae.services.experiment_asset_contract import (
    CandidateDefinition,
    ComponentDefinition,
    SuiteDefinition,
)
from sandbox import packages


def check_schema(schema, value=None, *, validate=False):
    def local(item):
        if isinstance(item, dict):
            if any(key in item for key in ("$ref", "$dynamicRef", "$id")):
                raise InputValidationError("Artifact schemas must be self-contained")
            for child in item.values():
                local(child)
        elif isinstance(item, list):
            for child in item:
                local(child)

    local(schema)
    try:
        Draft202012Validator.check_schema(schema)
        if validate:
            json.dumps(value, allow_nan=False)
            Draft202012Validator(schema).validate(value)
    except (ValueError, TypeError, SchemaError, SchemaValidationError) as exc:
        raise InputValidationError("The value does not match its finite JSON contract") from exc


def runtime_identity():
    root = Path(__file__).resolve().parents[1]
    files = [
        root / "innermind" / "replay.py",
        root / "innermind" / "generation.py",
        root / "core" / "model_registry.py",
        root / "core" / "llms.py",
        Path(__file__).with_name("experiment_predictions.py"),
        Path(__file__).with_name("llm_context.py"),
        Path(__file__).parent / "transcripts" / "chatml.py",
        Path(__file__).parent / "transcripts" / "normalizer.py",
    ]
    return context_graph.fingerprint(
        {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    )


def scoring_identity():
    root = Path(__file__).resolve().parents[1]
    files = sorted((root / "innermind").rglob("*.py")) + [root / "core" / "decisions.py"]
    return context_graph.fingerprint(
        {
            "files": {
                str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files
            },
            "judges": [asdict(model) for model in model_registry.decision_models()],
        }
    )


def get(project, identifier, kind=None):
    asset = ExperimentAsset.objects.filter(project=project, pk=identifier).first()
    if asset is None or (kind and asset.kind != kind):
        raise InputValidationError("Select a retained asset of the required kind in this project")
    return asset


def describe(asset):
    return {
        "id": str(asset.pk),
        "kind": asset.kind,
        "name": asset.name,
        "fingerprint": asset.fingerprint,
        "definition": asset.definition,
        "parent": str(asset.parent_id) if asset.parent_id else None,
    }


def definition(project, kind, specification):
    contracts = {
        "component": ComponentDefinition,
        "candidate": CandidateDefinition,
        "suite": SuiteDefinition,
    }
    if kind not in contracts:
        raise InputValidationError("Choose a component, candidate or suite")
    try:
        parsed = contracts[kind].model_validate(specification)
    except ValidationError as exc:
        raise InputValidationError(str(exc)) from exc
    data = parsed.model_dump(mode="json", by_alias=True)
    if kind == "component":
        for ports in (data["inputs"], data["outputs"]):
            for name, port in ports.items():
                if not name.isidentifier() or name.startswith("_"):
                    raise InputValidationError("Use public identifier names for component ports")
                check_schema(port["schema"])
        check_schema(data["parameters"])
        manifest = {
            "version": 1,
            "runtime": data["runtime"],
            "limits": data["limits"],
            "steps": [{"name": "Execute", "entrypoint": data["entrypoint"]}],
        }
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as package:
            for name, content in data["files"].items():
                if name == "manifest.json":
                    raise InputValidationError(
                        "The runtime manifest is generated from the component contract"
                    )
                package.writestr(name, content)
            package.writestr("manifest.json", json.dumps(manifest))
        package_contract.inspect_bytes(archive.getvalue(), runtime=packages.runtime_id())
    else:
        check_schema(data["input_schema"])
        check_schema(data["output_schema"])
    if kind == "candidate":
        if data["kind"] in {"catalogue", "agent"}:
            model = model_registry.model(data["model"]) or next(
                (item for item in model_registry.CATALOG if item.slug == data["model"]), None
            )
            identity = model.name if model else data["model"]
            if model_registry.is_decision_model(identity):
                raise InputValidationError(
                    "Decision models require the native decision benchmark adapter"
                )
            if model is None:
                catalog, available = model_catalog.fetch_model_catalog()
                if not available:
                    raise InputValidationError(
                        "OpenRouter catalogue unavailable. Retry candidate preparation."
                    )
                if not any(entry["id"] == identity for entry in catalog):
                    raise InputValidationError(
                        "Select an available catalogue model by its exact ID"
                    )
            data["model"] = identity
            data["runtime"] = runtime_identity()
        elif data["kind"] == "component":
            component = get(project, data["component"], "component")
            manifest = component.definition
            if set(manifest["inputs"]) != {"input"} or set(manifest["outputs"]) != {"output"}:
                raise InputValidationError("A prediction component declares input and output ports")
            check_schema(manifest["parameters"], data["parameters"], validate=True)
            data["component_fingerprint"] = component.fingerprint
            data["runtime"] = manifest["runtime"]
        else:
            binding = research_evidence.published_model(project, data["job"])
            if binding is None:
                raise InputValidationError(
                    "The training job has no verified published checkpoint in this project"
                )
            if (
                data["checkpoint_identity"]
                and data["checkpoint_identity"] != binding["fingerprint"]
            ):
                raise InputValidationError(
                    "The training job's published checkpoint differs from the requested identity"
                )
            data["checkpoint"] = binding
    if kind == "suite":
        source = EvalSet.objects.filter(pk=data["eval_set"], project=project).first()
        if source is None:
            raise InputValidationError("Select a benchmark test set in this project")
        data["matrix"] = source.matrix_snapshot()
        if not data["matrix"]:
            raise InputValidationError("A benchmark suite needs enabled tests")
        data["runtime"] = scoring_identity()
        data["judge_model"] = data["judge_model"] or model_registry.default_judge_model()
        data["decision_model"] = model_registry.decision_model().slug
        data["explanation_models"] = model_registry.model_chain(
            model_registry.TaskType.EVAL_EXPLANATION
        )
        data["aggregation"] = "mean_scored_metrics_and_rows"
    return data


@transaction.atomic
def publish(project, user, *, kind, name, specification, request_key, parent=None):
    if not name.strip() or not request_key or len(request_key) > 128:
        raise InputValidationError(
            "Provide an asset name and a request key of at most 128 characters"
        )
    Project.objects.lock(project.pk)
    request_fingerprint = context_graph.fingerprint(
        {
            "kind": kind,
            "name": name,
            "specification": specification,
            "parent": str(parent) if parent else None,
        }
    )
    existing = ExperimentAsset.objects.filter(project=project, request_key=request_key).first()
    if existing:
        if existing.request_fingerprint != request_fingerprint:
            raise InputValidationError(
                "This request key already identifies a different asset definition"
            )
        return existing
    previous = get(project, parent, kind) if parent else None
    data = definition(project, kind, specification)
    fingerprint = context_graph.fingerprint(
        {"kind": kind, "name": name, "definition": data, "parent": str(parent) if parent else None}
    )
    return ExperimentAsset.objects.create(
        project=project,
        created_by=user,
        kind=kind,
        name=name,
        definition=data,
        fingerprint=fingerprint,
        request_key=request_key,
        request_fingerprint=request_fingerprint,
        parent=previous,
    )
