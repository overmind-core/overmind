import base64
import hashlib
import json
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid5

import modal
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from pydantic import Field, model_validator

from agent_runtime.observations import stream_text
from overbae.core.errors import InputValidationError
from overbae.models import AgentAction, AgentArtifact, Project
from overbae.services import context_graph
from overbae.services.agents import activity, budgets, findings, receipts, workspaces
from overbae.services.agents.contracts import NativeObservation
from overbae.services.datasets import rows
from overbae.services.platform_operations import lifecycle, preparation, resources
from overbae.services.platform_operations.catalogue import encoded_at
from overbae.services.platform_operations.contracts import (
    ActionID,
    Arguments,
    Caller,
    Operation,
    Result,
)
from workshop_runtime.image import image, inspect_runtime, recipe_id

APP = "overmind-agent-workspace"
MAX_FILE = 10 * 1024 * 1024
MAX_LOG = 64 * 1024 * 1024


class ObservationClaimChangedError(InputValidationError):
    pass


class Input(Arguments):
    reference: str = Field(pattern=r"^(cell|action|agent_artifact):[0-9a-fA-F-]{36}$")
    path: str = Field(
        min_length=1,
        max_length=256,
        description="Path relative to data/. Read this input from data/<path> in Python.",
    )
    fingerprint: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional expected fingerprint. Admission verifies the reference and pins its exact content.",
    )


class Output(Arguments):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    path: str = Field(
        min_length=1,
        max_length=256,
        description="File your code creates relative to its working directory. The data/ directory is read-only.",
    )
    kind: findings.FileKind
    media_type: str = Field(default="application/octet-stream", max_length=128)


class Execute(Arguments):
    title: str = Field(min_length=1, max_length=255)
    code: str = Field(min_length=1, max_length=100000)
    inputs: list[Input] = Field(default_factory=list)
    outputs: list[Output] = Field(
        default_factory=list,
        description="Declare each file to retain. Omit for a log-only computation.",
    )
    timeout: int = Field(default=120, ge=1, le=1200)

    @model_validator(mode="after")
    def paths(self):
        for item in self.inputs:
            UUID(item.reference.split(":", 1)[1])
        for item in [*self.inputs, *self.outputs]:
            if "\0" in item.path or any(part in {"", ".", ".."} for part in item.path.split("/")):
                raise ValueError("File paths must be relative without empty or parent components")
        for files in (self.inputs, self.outputs):
            paths = {item.path for item in files}
            if len(paths) != len(files):
                raise ValueError("File paths must be unique within inputs and outputs")
            for path in paths:
                parent = path.rpartition("/")[0]
                while parent:
                    if parent in paths:
                        raise ValueError(f"{parent} cannot be both a file and directory")
                    parent = parent.rpartition("/")[0]
        if len({item.name for item in self.outputs}) != len(self.outputs):
            raise ValueError("Output names must be unique")
        if any(item.path.split("/")[0] == "data" for item in self.outputs):
            raise ValueError("Write outputs in the working directory outside read-only data/")
        return self


class Execution(Arguments):
    action: ActionID


class ExecutionPage(Execution):
    view: Literal["text", "bytes"] = "text"
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=2000, ge=1, le=65536)


class Artifact(Arguments):
    artifact: UUID
    view: Literal["auto", "text", "json", "bytes"] = "auto"
    value_path: str = Field(default="", max_length=600)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=2000, ge=1, le=65536)

    @model_validator(mode="after")
    def pointer_view(self):
        if self.value_path and self.view != "json":
            raise ValueError("A JSON Pointer requires the json view")
        return self


class Planned(Result):
    plan: dict


class Inspection(Result):
    action: str
    state: str


class ArtifactContent(Result):
    reference: str
    sha256: str
    size: int


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def source_caller(action):
    task = action.run.task
    return Caller(task.project, task.event.created_at, task=task)


def projection():
    snapshot = receipts.current_projection.get()
    if snapshot is not None and snapshot.get("metrics") is not None:
        return snapshot
    return None


def load_artifacts(project_id, identifiers):
    cache = projection()
    records = cache.setdefault(("artifacts", project_id), {}) if cache is not None else {}
    missing = {UUID(str(identifier)) for identifier in identifiers} - records.keys()
    if missing:
        records.update(
            AgentArtifact.objects.select_related("owner_action__run__task")
            .filter(project_id=project_id, owner_action__native_state="succeeded")
            .in_bulk(missing)
        )
    return records


def artifact_bytes(
    caller, identifier, *, seen=None, admitted=False, stamps=None, paths=None, proof_only=False
):
    artifact = load_artifacts(caller.project.pk, [identifier]).get(UUID(str(identifier)))
    if artifact is None:
        raise InputValidationError("The artifact is unavailable")
    if caller.task and not admitted:
        receipts.require_file_access(caller.task, artifact)
    seen = set() if seen is None else seen
    if artifact.pk in seen or len(seen) >= 64:
        raise InputValidationError("Artifact source lineage is cyclic or exceeds the read bound")
    descendants = {}
    validate_inputs(
        artifact.owner_action,
        caller=caller,
        seen=seen | {artifact.pk},
        admitted=True,
        stamps=stamps,
        paths=descendants,
        proof_only=True,
    )
    if paths is not None:
        paths[artifact.pk] = max(paths.get(artifact.pk, 0), 1)
        for pk, distance in descendants.items():
            paths[pk] = max(paths.get(pk, 0), distance + 1)
    data = verified_content(artifact, proof_only=proof_only)
    if stamps is not None:
        stamps[f"agent_artifact:{artifact.pk}"] = artifact.sha256
    return artifact, data


def read_verified(source, limit, expected, *, size=None, proof_only=False):
    projection = receipts.current_projection.get()
    metrics = projection.get("metrics") if projection else None
    if metrics is not None:
        sources = projection["sources"]
        key = (source.name, expected)
        sources.add(key)
        metrics["distinct_sources"] = len(sources)
        metrics["source_checks"] = metrics.get("source_checks", 0) + 1
        verified = projection.setdefault("verified", set())
        identity = (key, size, limit)
        if proof_only and identity in verified:
            metrics["proof_hits"] = metrics.get("proof_hits", 0) + 1
            return None
    try:
        with source.open("rb") as stream:
            if metrics is not None:
                metrics["file_opens"] = metrics.get("file_opens", 0) + 1
            data = stream.read(limit + 1)
            if metrics is not None:
                metrics["file_bytes"] = metrics.get("file_bytes", 0) + len(data)
        if len(data) > limit:
            raise InputValidationError("Workspace inputs exceed the transfer limit")
        if (size is not None and len(data) != size) or digest(data) != expected:
            raise InputValidationError(
                "The retained artifact bytes changed"
                if size is not None
                else "The workspace source changed"
            )
        if metrics is not None:
            verified.add(identity)
        return None if proof_only else data
    except (InputValidationError, OSError):
        if metrics is not None:
            metrics["file_errors"] = metrics.get("file_errors", 0) + 1
        raise


def verified_content(artifact, *, proof_only=False):
    return read_verified(
        artifact.file, MAX_FILE, artifact.sha256, size=artifact.size, proof_only=proof_only
    )


def input_bytes(
    caller, item, *, seen=None, admitted=False, stamps=None, paths=None, proof_only=False
):
    from overbae.services.platform_operations import OPERATIONS  # The registry includes workspaces.

    kind, identifier = item["reference"].split(":", 1)
    if kind == "cell":
        if not OPERATIONS["query_dataset_version"].allowed(caller):
            raise InputValidationError("Dataset bytes are outside the current read scope")
        cell = preparation.source(caller.project, identifier, item["fingerprint"])
        try:
            data = read_verified(rows.frame_path(cell), workspaces.MAX_INPUT, cell.fingerprint)
        except (rows.RowStoreError, FileNotFoundError) as error:
            raise InputValidationError("The workspace source is unavailable") from error
    elif kind == "agent_artifact":
        if not OPERATIONS["inspect_agent_artifact"].allowed(caller):
            raise InputValidationError("Artifact bytes are outside the current read scope")
        artifact, data = artifact_bytes(
            caller,
            identifier,
            seen=seen,
            admitted=admitted,
            stamps=stamps,
            paths=paths,
            proof_only=proof_only,
        )
        if artifact.sha256 != item["fingerprint"]:
            raise InputValidationError("The input artifact changed")
        if proof_only:
            if (
                artifact.size > workspaces.MAX_INPUT
                or artifact.size != item["bytes"]
                or artifact.sha256 != item["sha256"]
            ):
                raise InputValidationError("An admitted workspace input changed")
            return None
    else:
        data = encode(resources.validate_pinned_receipt(caller, item["receipt"]))
    if len(data) > workspaces.MAX_INPUT:
        raise InputValidationError("Workspace inputs exceed the transfer limit")
    return data


def propose(caller, args):
    pins = []
    total = 0
    for item in args.inputs:
        pin = item.model_dump(mode="json")
        if item.reference.startswith("action:"):
            pin["receipt"] = resources.pin_receipt(caller, item.reference[7:])
            if item.fingerprint is not None and pin["receipt"]["fingerprint"] != item.fingerprint:
                raise InputValidationError("The input receipt fingerprint changed")
            pin["fingerprint"] = pin["receipt"]["fingerprint"]
        elif item.fingerprint is None:
            pin["fingerprint"] = resources.bind_source(caller, item.reference)["fingerprint"]
        data = input_bytes(caller, pin)
        total += len(data)
        if total > workspaces.MAX_INPUT:
            raise InputValidationError("Workspace inputs exceed the aggregate transfer limit")
        pins.append({**pin, "sha256": digest(data), "bytes": len(data)})
    plan = {
        "title": args.title,
        "code_sha256": digest(args.code.encode()),
        "inputs": pins,
        "outputs": [item.model_dump(mode="json") for item in args.outputs],
        "timeout": args.timeout,
        "runtime_recipe": recipe_id(),
    }
    return {"plan": {**plan, "fingerprint": context_graph.fingerprint(plan)}}


def authority_operations(action, *, seen=None):
    from overbae.services.platform_operations import (
        OPERATIONS,
    )  # Source readers register their own dependencies.

    seen = set() if seen is None else seen
    if action.pk in seen or len(seen) >= 64:
        raise InputValidationError("Workspace source lineage exceeds its authority bound")
    seen.add(action.pk)
    names = set()
    for item in action.result["plan"]["inputs"]:
        if item["reference"].startswith("cell:"):
            names.add("query_dataset_version")
        elif item["reference"].startswith("agent_artifact:"):
            names.add("inspect_agent_artifact")
            identifier = UUID(item["reference"].partition(":")[2])
            artifact = load_artifacts(action.run.task.project_id, [identifier]).get(identifier)
            if artifact is None:
                raise InputValidationError("The source artifact is unavailable")
            names.update(authority_operations(artifact.owner_action, seen=seen))
        if "receipt" in item:
            reader = OPERATIONS.get(item["receipt"]["operation"])
            if not reader or not reader.workspace_source:
                raise InputValidationError("The pinned source reader is unavailable")
            names.update((reader.name, *reader.requires_operations))
    seen.remove(action.pk)
    return names


def native_identity(action):
    return [
        lifecycle.reference(
            "workspace", action, action.result["plan"], request_key=f"agent-code:{action.pk}"
        )
    ]


def require_authority(action):
    reference = native_identity(action)[0]
    lifecycle.require_authority(
        action, {key: value for key, value in reference.items() if key != "fingerprint"}
    )


def validate_inputs(
    action, *, caller=None, seen=None, admitted=False, stamps=None, paths=None, proof_only=False
):
    if caller is None:
        require_authority(action)
        caller = source_caller(action)
        admitted = True
    seen = seen or set()
    inputs = action.result["plan"]["inputs"]
    cache = projection() if proof_only and caller.task else None
    proof = None
    if cache is not None:
        task = caller.task
        key = (
            "inputs",
            caller.project.pk,
            task.pk,
            task.version,
            task.assignment_revision,
            task.objective_record.authority_revision,
            task.objective_record.plan_revision,
            context_graph.fingerprint(task.grant),
            admitted,
            context_graph.fingerprint(inputs),
        )
        proof = cache.get(key)
    values = []
    if proof is not None:
        verified, descendants = proof
        if seen.intersection(descendants) or len(seen) + max(descendants.values(), default=0) > 64:
            raise InputValidationError(
                "Artifact source lineage is cyclic or exceeds the read bound"
            )
        metrics = cache["metrics"]
        metrics["lineage_hits"] = metrics.get("lineage_hits", 0) + 1
    else:
        verified, descendants = {}, {}
        if cache is not None:
            load_artifacts(
                caller.project.pk,
                [
                    item["reference"].partition(":")[2]
                    for item in inputs
                    if item["reference"].startswith("agent_artifact:")
                ],
            )
        for item in inputs:
            data = input_bytes(
                caller,
                item,
                seen=seen,
                admitted=admitted,
                stamps=verified,
                paths=descendants,
                proof_only=proof_only,
            )
            if data is not None and (len(data) != item["bytes"] or digest(data) != item["sha256"]):
                raise InputValidationError("An admitted workspace input changed")
            verified[item["reference"]] = item["fingerprint"]
            if not proof_only:
                values.append(data)
        if cache is not None:
            cache[key] = verified, descendants
    if stamps is not None:
        stamps.update(verified)
    if paths is not None:
        paths.update(descendants)
    return values


def start(action):
    budgets.require_compute_allowance(action.run.task, action)
    action.retained = {
        **action.retained,
        "workspace": {
            "name": f"agent-code-{action.pk}",
            "environment": workspaces.environment(),
            "runtime_recipe": action.result["plan"]["runtime_recipe"],
            "execution": str(action.pk),
            "creation_started": False,
        },
    }
    action.save(update_fields=["retained"])


@transaction.atomic
def retain(action, **updates):
    Project.objects.lock(action.run.task.project_id)
    current = require_claim(action)
    current.retained = {
        **current.retained,
        "workspace": {**current.retained["workspace"], **updates},
    }
    current.save(update_fields=["retained"])
    action.retained = current.retained
    activity.changed(action.run.task)


def require_claim(action):
    current = AgentAction.objects.get(pk=action.pk)
    if (
        current.native_claim_token != action.native_claim_token
        or current.native_state in lifecycle.TERMINAL
    ):
        raise ObservationClaimChangedError("The workspace observation claim changed")
    return current


def lookup(saved):
    try:
        if saved.get("sandbox"):
            return modal.Sandbox.from_id(saved["sandbox"])
        return modal.Sandbox.from_name(APP, saved["name"], environment_name=saved["environment"])
    except modal.exception.NotFoundError:
        return None


def attach(action):
    saved = action.retained["workspace"]
    sandbox = lookup(saved)
    if sandbox is None:
        if saved["creation_started"]:
            return None
        workspaces.require_runtime(saved)
        app = modal.App.lookup(APP, create_if_missing=True, environment_name=saved["environment"])
        workspace_image = image().build(app)
        with transaction.atomic():
            require_authority(action)
            budgets.require_compute_allowance(action.run.task, action)
            seconds = min(1800, int((action.native_deadline - timezone.now()).total_seconds()))
            if seconds < action.result["plan"]["timeout"]:
                raise InputValidationError(
                    "The native deadline cannot cover this execution"
                ) from None
            retain(
                action,
                creation_started=True,
                expires_at=(timezone.now() + timedelta(seconds=seconds + 900)).isoformat(),
            )
        sandbox = modal.Sandbox.create(
            "sleep",
            str(seconds),
            app=app,
            name=saved["name"],
            image=workspace_image,
            cpu=(2, 2),
            memory=(4096, 4096),
            timeout=seconds,
            block_network=True,
            secrets=[],
            include_oidc_identity_token=False,
        )
    retain(action, sandbox=sandbox.object_id)
    return sandbox


def stored_bytes(key, expected, *, limit=MAX_FILE):
    with default_storage.open(key, "rb") as stream:
        data = stream.read(limit + 1)
    if len(data) != expected["size"] or digest(data) != expected["sha256"]:
        raise InputValidationError("Retained workspace output bytes changed")
    return data


def retain_log(action, sandbox):
    saved = action.retained["workspace"]
    existing = saved.get("log")
    if existing and default_storage.exists(existing["file"]):
        stored_bytes(existing["file"], existing, limit=MAX_LOG)
        return
    payload = workspaces.rpc(
        sandbox, {"operation": "log", "execution": str(action.pk)}, operation="file"
    )
    data = base64.b64decode(payload["base64"], validate=True)
    if len(data) > MAX_LOG or payload["bytes"] != len(data) or payload["sha256"] != digest(data):
        raise InputValidationError("Workspace log transfer failed verification")
    item = {
        "file": f"agent-workspaces/{action.run.task.project_id}/{action.pk}/{digest(data)}.log",
        "sha256": digest(data),
        "size": len(data),
    }
    if existing is not None and existing != item:
        raise InputValidationError("The terminal workspace log changed")
    retain(action, log=item)
    if not default_storage.exists(item["file"]):
        key = default_storage.save(item["file"], ContentFile(data))
        if key != item["file"]:
            raise InputValidationError("Workspace log storage identity conflicted")
    stored_bytes(item["file"], item, limit=MAX_LOG)


def collect_outputs(action, sandbox):
    saved = action.retained["workspace"]
    manifest = {item["name"]: item for item in saved.get("publication") or ()}
    collected = []
    total = 0
    for output in action.result["plan"]["outputs"]:
        existing = manifest.get(output["name"])
        if existing and default_storage.exists(existing["file"]):
            stored_bytes(existing["file"], existing)
            total += existing["size"]
            collected.append((existing, None))
            continue
        payload = workspaces.rpc(
            sandbox, {"operation": "output", "path": output["path"]}, operation="file"
        )
        data = base64.b64decode(payload["base64"], validate=True)
        if (
            len(data) > MAX_FILE
            or payload["sha256"] != digest(data)
            or payload["bytes"] != len(data)
        ):
            raise InputValidationError("Workspace output transfer failed verification")
        item = {
            **output,
            "sha256": digest(data),
            "size": len(data),
            "file": f"agent-artifacts/{action.run.task.project_id}/{action.pk}/{digest(data)}/{output['name']}",
        }
        if existing is not None and existing != item:
            raise InputValidationError("Declared workspace output changed after execution")
        total += len(data)
        if total > workspaces.MAX_INPUT:
            raise InputValidationError("Workspace outputs exceed the aggregate transfer limit")
        collected.append((item, data))
    retain(action, publication=[item for item, _ in collected])
    for item, data in collected:
        if data is not None and not default_storage.exists(item["file"]):
            key = default_storage.save(item["file"], ContentFile(data))
            if key != item["file"]:
                raise InputValidationError("Workspace artifact storage identity conflicted")
        stored_bytes(item["file"], item)


def finish_cleanup(action, sandbox, observation):
    require_claim(action)
    saved = action.retained["workspace"]
    if sandbox is None and saved["creation_started"] and not saved.get("stopped_at"):
        sandbox = lookup(saved)
        if sandbox is None and timezone.now() < datetime.fromisoformat(saved["expires_at"]):
            return NativeObservation(state="running", result={"state": "cleanup_pending"})
    if sandbox is not None and workspaces.terminate(sandbox) is None:
        return NativeObservation(state="running", result={"state": "cleanup_pending"})
    retain(action, stopped_at=timezone.now().isoformat())
    return observation


def advance(action):
    saved = action.retained["workspace"]
    if action.native_state == "cancel_requested":
        return NativeObservation(state="running")
    require_authority(action)
    if (
        saved.get("publication") is not None
        and saved.get("log")
        and all(default_storage.exists(item["file"]) for item in saved["publication"])
        and default_storage.exists(saved["log"]["file"])
    ):
        validate_inputs(action)
        stored_bytes(saved["log"]["file"], saved["log"], limit=MAX_LOG)
        return finish_cleanup(
            action,
            None if saved.get("stopped_at") else lookup(saved),
            NativeObservation(
                state="succeeded",
                result={"state": "completed", "execution": saved["terminal_reply"]},
            ),
        )
    sandbox = attach(action)
    if sandbox is None:
        if timezone.now() >= datetime.fromisoformat(action.retained["workspace"]["expires_at"]):
            return finish_cleanup(
                action,
                None,
                NativeObservation(
                    state="failed",
                    result={
                        "state": "failed",
                        "error": "Workspace creation expired without a retained acknowledgement",
                    },
                ),
            )
        return NativeObservation(state="submission_unknown", submission_acknowledged=False)
    saved = action.retained["workspace"]
    if not saved.get("runtime"):
        retain(action, runtime=inspect_runtime(sandbox))
    if sandbox.poll() is not None and not saved.get("terminal_reply"):
        return finish_cleanup(
            action,
            sandbox,
            NativeObservation(
                state="failed",
                result={
                    "state": "failed",
                    "error": "Workspace exited before its result was retained",
                },
            ),
        )
    if not saved.get("terminal_reply"):
        workspaces.rpc(sandbox, operation="ensure")
        if not saved.get("staged"):
            inputs = validate_inputs(action)
            for item, data in zip(action.result["plan"]["inputs"], inputs, strict=True):
                workspaces.stage(sandbox, item["path"], data)
            retain(action, staged=True)
        code = action.arguments["validated_parameters"]["code"]
        if digest(code.encode()) != action.result["plan"]["code_sha256"]:
            raise InputValidationError("The admitted workspace code changed")
        require_authority(action)
        reply = workspaces.rpc(
            sandbox,
            {
                "operation": "submit",
                "execution": str(action.pk),
                "code": code,
                "timeout": action.result["plan"]["timeout"],
            },
        )
        if reply["state"] in {"accepted", "running"}:
            return NativeObservation(
                state="running",
                submission_acknowledged=True,
                provider_reference=sandbox.object_id,
                result={"state": "running", "progress": reply},
            )
        retain(action, terminal_reply=reply)
    reply = action.retained["workspace"]["terminal_reply"]
    retain_log(action, sandbox)
    if reply.get("state") == "unknown":
        return finish_cleanup(
            action,
            sandbox,
            NativeObservation(state="failed", result={"state": "unknown", "execution": reply}),
        )
    if reply.get("exit_code") != 0:
        return finish_cleanup(
            action,
            sandbox,
            NativeObservation(state="failed", result={"state": "failed", "execution": reply}),
        )
    collect_outputs(action, sandbox)
    return finish_cleanup(
        action,
        sandbox,
        NativeObservation(
            state="succeeded",
            submission_acknowledged=True,
            provider_reference=sandbox.object_id,
            result={"state": "completed", "execution": reply},
        ),
    )


def settle(action):
    try:
        return advance(action)
    except ObservationClaimChangedError:
        raise
    except (InputValidationError, ValueError, rows.RowStoreError, FileNotFoundError) as error:
        saved = action.retained["workspace"]
        sandbox = (
            lookup(saved) if saved["creation_started"] and not saved.get("stopped_at") else None
        )
        return finish_cleanup(
            action,
            sandbox,
            NativeObservation(
                state="failed",
                result={
                    "state": "failed",
                    "error": str(error)[:1000],
                    **(
                        {"execution": saved["terminal_reply"]}
                        if saved.get("terminal_reply")
                        else {}
                    ),
                },
            ),
        )


def cancel(action):
    saved = action.retained["workspace"]
    sandbox = lookup(saved) if saved["creation_started"] and not saved.get("stopped_at") else None
    return finish_cleanup(
        action,
        sandbox,
        NativeObservation(
            state="cancelled", cancellation_acknowledged=True, result={"state": "cancelled"}
        ),
    )


def publish(action, observation):
    validate_inputs(action)
    saved = action.retained["workspace"]
    if (
        not saved.get("stopped_at")
        or "publication" not in saved
        or len(saved["publication"]) != len(action.result["plan"]["outputs"])
    ):
        raise InputValidationError("Workspace publication or cleanup is incomplete")
    outputs = []
    for item in saved["publication"]:
        stored_bytes(item["file"], item)
        artifact, created = AgentArtifact.objects.get_or_create(
            owner_action=action,
            name=item["name"],
            defaults={
                "id": uuid5(action.pk, item["name"]),
                "project": action.run.task.project,
                "file": item["file"],
                "kind": item["kind"],
                "media_type": item["media_type"],
                "sha256": item["sha256"],
                "size": item["size"],
                "metadata": {"runtime": saved["runtime"], "execution": str(action.pk)},
                "source_references": [pin["reference"] for pin in action.result["plan"]["inputs"]],
            },
        )
        if not created and (
            artifact.sha256 != item["sha256"] or artifact.file.name != item["file"]
        ):
            raise InputValidationError("The retained output name has different bytes")
        outputs.append(
            {
                "reference": f"agent_artifact:{artifact.pk}",
                "name": artifact.name,
                "kind": artifact.kind,
                "sha256": artifact.sha256,
                "size": artifact.size,
                "readback": artifact_reader(artifact),
            }
        )
    return observation.model_copy(
        update={
            "result": {
                **observation.result,
                "artifacts": outputs,
                "runtime": saved["runtime"],
                "readback": {
                    "operation": "inspect_workspace",
                    "parameters": {"action": str(action.pk)},
                },
            }
        }
    )


def text_page(text, args, operation):
    end = min(args.offset + args.limit, len(text))
    return {
        "text": text[args.offset : end],
        "offset": args.offset,
        "next_offset": end if end < len(text) else None,
        "total_chars": len(text),
        "readback": {"operation": operation, "parameters": args.model_dump(mode="json")},
    }


def byte_page(data, args):
    end = min(args.offset + args.limit, len(data))
    return {
        "base64": base64.b64encode(data[args.offset : end]).decode(),
        "offset": args.offset,
        "next_offset": end if end < len(data) else None,
    }


def inspect(caller, args):
    action = receipts.readable(caller, args.action)
    if action.operation != "execute_workspace":
        raise InputValidationError("Select a workspace execution")
    receipts.require_output(caller.task, action.pk, f"action:{action.pk}")
    validate_inputs(action, caller=caller, proof_only=True)
    saved = action.retained["workspace"]
    log = saved.get("log")
    output = content = None
    if log:
        data = stored_bytes(log["file"], log, limit=MAX_LOG)
        if args.view == "bytes":
            output = {**byte_page(data, args), "sha256": log["sha256"], "size": log["size"]}
        else:
            content = {
                **text_page(stream_text(data.decode("utf-8")), args, "inspect_workspace"),
                "sha256": log["sha256"],
            }
    return {
        "action": str(action.pk),
        **receipts.diagnostics(action),
        "state": action.native_state,
        "artifacts": action.result.get("artifacts", []),
        "runtime": saved.get("runtime"),
        "usage": None,
        "output": output,
        "content": content,
    }


@transaction.atomic
def request_cancel(caller, args):
    Project.objects.lock(caller.project.pk)
    action = receipts.readable(caller, args.action)
    if action.operation != "execute_workspace" or action.native_owner_id:
        raise InputValidationError("Select an owned workspace execution")
    if caller.task.assignment_key and action.run.task.assignment_key != caller.task.assignment_key:
        raise InputValidationError("Only the workspace owner or objective lead can cancel it")
    if action.native_state not in lifecycle.TERMINAL:
        AgentAction.objects.filter(pk=action.pk).update(
            native_state="cancel_requested", native_next_attempt_at=timezone.now()
        )
    action.refresh_from_db()
    return {"action": str(action.pk), "state": action.native_state}


def inspect_artifact(caller, args):
    artifact, data = artifact_bytes(caller, args.artifact)
    if args.view == "bytes":
        page = byte_page(data, args)
        if page["next_offset"] is not None:
            page["readback"] = {
                "operation": "inspect_agent_artifact",
                "parameters": {**args.model_dump(mode="json"), "offset": page["next_offset"]},
            }
    else:
        try:
            text = (
                None if args.view == "auto" and artifact.kind == "binary" else data.decode("utf-8")
            )
        except UnicodeDecodeError as error:
            if args.view != "auto":
                raise InputValidationError(
                    "This artifact is not UTF-8; select the bytes view"
                ) from error
            text = None
        if text is None:
            page = {
                "readback": {
                    "operation": "inspect_agent_artifact",
                    "parameters": {**args.model_dump(mode="json"), "view": "bytes"},
                }
            }
        else:
            if args.view == "json":
                try:
                    value = json.loads(text)
                except ValueError as error:
                    raise InputValidationError("This artifact is not valid JSON") from error
                text = encoded_at(value, args.value_path)
            page = {"content": text_page(text, args, "inspect_agent_artifact")}
    return {
        "reference": f"agent_artifact:{artifact.pk}",
        "resource_uri": f"overmind://agent-artifacts/{artifact.pk}",
        "name": artifact.name,
        "kind": artifact.kind,
        "media_type": artifact.media_type,
        "sha256": artifact.sha256,
        "size": artifact.size,
        "source_references": artifact.source_references,
        "owner_action": str(artifact.owner_action_id),
        **page,
    }


def reopen_artifact(caller, result):
    artifact, _ = artifact_bytes(caller, result["reference"].partition(":")[2], proof_only=True)
    if artifact.sha256 != result["sha256"] or artifact.size != result["size"]:
        raise InputValidationError("The retained artifact changed")
    return result


def artifact_reader(artifact):
    parameters = {"artifact": str(artifact.pk)}
    if artifact.kind == "binary" or (
        artifact.kind == "table" and not artifact.media_type.startswith("text/")
    ):
        parameters["view"] = "bytes"
    return {"operation": "inspect_agent_artifact", "parameters": parameters}


def bind_artifact(caller, reference):
    artifact, _ = artifact_bytes(caller, UUID(reference.partition(":")[2]), proof_only=True)
    return {
        "reference": f"agent_artifact:{artifact.pk}",
        "fingerprint": artifact.sha256,
        "readback": artifact_reader(artifact),
        "file": {
            "name": artifact.name,
            "kind": artifact.kind,
            "bytes": artifact.size,
            "owner_action": str(artifact.owner_action_id),
        },
        "related": artifact.source_references,
    }


def reopen_workspace(caller, result):
    action = receipts.readable(caller, result["action"])
    receipts.require_output(caller.task, action.pk, f"action:{action.pk}")
    validate_inputs(action, caller=caller, proof_only=True)
    saved_outputs(caller, result)
    page = result.get("content") or result.get("output")
    if page:
        log = action.retained["workspace"].get("log")
        if not log or page["sha256"] != log["sha256"]:
            raise InputValidationError("The retained workspace log changed")
        stored_bytes(log["file"], log, limit=MAX_LOG)
    return result


def workspace_outputs(result):
    outputs = {}
    if files := [item["reference"] for item in result.get("artifacts", [])]:
        outputs["artifact"] = files
    execution = result.get("execution") or {}
    if (
        result.get("state") == "completed"
        and execution.get("state") == "completed"
        and execution.get("exit_code") == 0
        and execution.get("execution")
    ):
        outputs["execution"] = [f"action:{execution['execution']}"]
    return outputs


def check_acceptance(caller, action, request):
    if caller.task:
        receipts.reachable(caller.task, action.pk)
    stamps = {}
    validate_inputs(action, caller=caller, admitted=True, stamps=stamps, proof_only=True)
    input_stamps = dict(stamps)
    refs, kinds = [], {}
    artifacts = {
        f"agent_artifact:{artifact.pk}": artifact
        for artifact in action.artifacts.filter(project=caller.project)
    }
    for item in action.result.get("artifacts", []):
        artifact = artifacts.get(item["reference"])
        if artifact is None or artifact.sha256 != item["sha256"] or artifact.kind != item["kind"]:
            return findings.unavailable("source_unavailable", "The published artifact changed")
        verified_content(artifact, proof_only=True)
        stamps[item["reference"]] = artifact.sha256
        refs.append(item["reference"])
        kinds[item["reference"]] = artifact.kind
        if (
            isinstance(request.validator_parameters, findings.FileParameters)
            and artifact.kind == "json"
            and (not request.references or item["reference"] in request.references)
        ):
            try:
                json.loads(verified_content(artifact))
            except (ValueError, UnicodeDecodeError):
                return findings.unavailable(
                    "invalid_file_content", "The declared JSON file is not valid JSON"
                )
    if isinstance(request.validator_parameters, findings.FileParameters):
        parameters = request.validator_parameters
        if any(kinds.get(ref) != parameters.content_kind for ref in (request.references or refs)):
            return findings.unavailable(
                "wrong_file_kind", "The selected output has a different file content kind"
            )
        if any(input_stamps.get(item.reference) != item.fingerprint for item in parameters.sources):
            return findings.unavailable(
                "source_mismatch",
                "The selected output lacks the required verified source provenance",
            )
    outputs = workspace_outputs(action.result)
    if outputs.get("execution") != [f"action:{action.pk}"] or action.retained.get(
        "workspace", {}
    ).get("terminal_reply") != action.result.get("execution"):
        return findings.unavailable(
            "execution_incomplete", "The workspace lacks its successful execution receipt"
        )
    return findings.completed_native(
        caller,
        action,
        request,
        NativeObservation(state="succeeded", result=action.result),
        outputs,
        stamps=stamps,
    )


def inspect_output(caller, action, reference):
    if reference == f"action:{action.pk}":
        checked = check_acceptance(
            caller,
            action,
            findings.OutputSelection(
                validator="execution.completed.v1", references=[reference], validity="revalidate"
            ),
        )
        execution = action.result.get("execution") or {}
        return findings.inspected_output(
            reference,
            checked,
            {
                key: execution[key]
                for key in ("execution", "state", "exit_code", "request_sha256")
                if key in execution
            },
        )
    if reference not in {item["reference"] for item in action.result.get("artifacts", [])}:
        raise InputValidationError("The artifact does not belong to this execution")
    # Review stamps cover a fixed byte projection, independent of interactive paging defaults.
    projection = inspect_artifact(
        caller, Artifact(artifact=reference.partition(":")[2], view="bytes", limit=12000)
    )
    projection.pop("readback", None)
    return findings.OutputInspection(
        reference=reference,
        fingerprint=projection["sha256"],
        projection=projection,
    )


def saved_outputs(caller, result):
    for item in result.get("artifacts", []):
        artifact_bytes(caller, item["reference"].partition(":")[2], proof_only=True)
    return result


OPERATIONS = (
    Operation(
        "execute_workspace",
        "Run offline Python. Read pinned inputs at data/<path> (cells as Parquet, receipts as JSON, artifacts as original bytes). Print diagnostics or write each declared output file in the working directory. Files are retained as artifacts.",
        Execute,
        propose,
        Planned,
        "author",
        "task",
        execution="async",
        cancellation="physical",
        start_action=start,
        settle_action=settle,
        cancel_action=cancel,
        publish_action=publish,
        native_identity=native_identity,
        authority_operations=authority_operations,
        acceptance_validators=(
            "artifact.retained.v1",
            "artifact.file.v1",
            "execution.completed.v1",
        ),
        check_acceptance=check_acceptance,
        inspect_output=inspect_output,
        output_reader="inspect_agent_artifact",
        project_saved_read=saved_outputs,
        receipt_fields=("state", "execution", "artifacts", "runtime", "readback"),
        artifact_fields=("artifacts",),
        output_kinds=("artifact", "execution"),
        outputs=workspace_outputs,
    ),
    Operation(
        "inspect_workspace",
        "Inspect an authorized workspace and retained log text without compute. Text offsets count characters; select bytes for exact base64 byte pages.",
        ExecutionPage,
        inspect,
        Inspection,
        project_saved_read=reopen_workspace,
        remote_read=True,
        receipt_fields=(
            "action",
            "state",
            "error",
            "reason",
            "code",
            "execution",
            "artifacts",
            "runtime",
            "output",
            "content",
        ),
    ),
    Operation(
        "cancel_workspace",
        "Cancel an owned workspace execution and reconcile provider termination.",
        Execution,
        request_cancel,
        Inspection,
        "author",
        "task",
    ),
    Operation(
        "inspect_agent_artifact",
        "Read retained text or binary metadata with a byte readback. Select json with value_path (JSON Pointer) for a value, or bytes for exact base64. Text and JSON offsets count characters. Bytes offsets count bytes.",
        Artifact,
        inspect_artifact,
        ArtifactContent,
        source_kinds=("agent_artifact",),
        bind_source=bind_artifact,
        project_saved_read=reopen_artifact,
        remote_read=True,
        receipt_fields=(
            "reference",
            "name",
            "kind",
            "media_type",
            "sha256",
            "size",
            "source_references",
            "owner_action",
            "base64",
            "offset",
            "next_offset",
            "readback",
            "content",
        ),
    ),
)
