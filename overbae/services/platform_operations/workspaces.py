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

from overbae.core.errors import InputValidationError
from overbae.models import AgentAction, AgentArtifact, Project
from overbae.services import context_graph
from overbae.services.agents import budgets, findings, receipts, workspaces
from overbae.services.agents.contracts import NativeObservation
from overbae.services.datasets import rows
from overbae.services.platform_operations import lifecycle, preparation, resources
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
MAX_INPUT = 256 * 1024 * 1024
MAX_LOG = 64 * 1024 * 1024


class ObservationClaimChangedError(InputValidationError):
    pass


class Input(Arguments):
    reference: str = Field(pattern=r"^(cell|action|agent_artifact):[0-9a-fA-F-]{36}$")
    path: str = Field(min_length=1, max_length=256)
    fingerprint: str | None = Field(default=None, min_length=1, max_length=128)


class Output(Arguments):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    path: str = Field(min_length=1, max_length=256)
    kind: Literal["report", "table", "json", "code", "binary"]
    media_type: str = Field(default="application/octet-stream", max_length=128)


class Execute(Arguments):
    title: str = Field(min_length=1, max_length=255)
    code: str = Field(min_length=1, max_length=100000)
    inputs: list[Input] = Field(default_factory=list, max_length=20)
    outputs: list[Output] = Field(min_length=1, max_length=20)
    timeout: int = Field(default=120, ge=1, le=1200)

    @model_validator(mode="after")
    def paths(self):
        for item in self.inputs:
            UUID(item.reference.split(":", 1)[1])
            if not item.reference.startswith("action:") and item.fingerprint is None:
                raise ValueError("Dataset and artifact inputs require their exact fingerprint")
        for item in [*self.inputs, *self.outputs]:
            if "\0" in item.path or any(part in {"", ".", ".."} for part in item.path.split("/")):
                raise ValueError("File paths must be relative without empty or parent components")
        if len({item.path for item in self.inputs}) != len(self.inputs):
            raise ValueError("Input paths must be unique")
        if len({item.name for item in self.outputs}) != len(self.outputs):
            raise ValueError("Output names must be unique")
        if len({item.path for item in self.outputs}) != len(self.outputs):
            raise ValueError("Output paths must be unique")
        return self


class Execution(Arguments):
    action: ActionID


class ExecutionPage(Execution):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=12000, ge=1, le=65536)


class Artifact(Arguments):
    artifact: UUID
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=12000, ge=1, le=65536)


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


def artifact_bytes(caller, identifier, *, seen=None, admitted=False):
    artifact = (
        AgentArtifact.objects.select_related("owner_action__run__task")
        .filter(pk=identifier, project=caller.project, owner_action__native_state="succeeded")
        .first()
    )
    if artifact is None:
        raise InputValidationError("The artifact is unavailable")
    if caller.task and not admitted:
        receipts.reachable(caller.task, artifact.owner_action_id)
    seen = set() if seen is None else seen
    if artifact.pk in seen or len(seen) >= 64:
        raise InputValidationError("Artifact source lineage is cyclic or exceeds the read bound")
    seen.add(artifact.pk)
    validate_inputs(artifact.owner_action, caller=caller, seen=seen, admitted=True)
    with artifact.file.open("rb") as stream:
        data = stream.read(MAX_FILE + 1)
    if len(data) != artifact.size or digest(data) != artifact.sha256:
        raise InputValidationError("The retained artifact bytes changed")
    seen.remove(artifact.pk)
    return artifact, data


def input_bytes(caller, item, *, seen=None, admitted=False):
    from overbae.services.platform_operations import OPERATIONS  # The registry includes workspaces.

    kind, identifier = item["reference"].split(":", 1)
    if kind == "cell":
        findings.require_read_scope(caller)
        if not OPERATIONS["query_dataset_version"].allowed(caller):
            raise InputValidationError("Dataset bytes are outside the current read scope")
        cell = preparation.source(caller.project, identifier, item["fingerprint"])
        rows.verify(cell)
        with rows.frame_path(cell).open("rb") as stream:
            data = stream.read(MAX_INPUT + 1)
    elif kind == "agent_artifact":
        if not OPERATIONS["inspect_agent_artifact"].allowed(caller):
            raise InputValidationError("Artifact bytes are outside the current read scope")
        artifact, data = artifact_bytes(caller, identifier, seen=seen, admitted=admitted)
        if artifact.sha256 != item["fingerprint"]:
            raise InputValidationError("The input artifact changed")
    else:
        data = encode(resources.validate_pinned_receipt(caller, item["receipt"]))
    if len(data) > MAX_INPUT:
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
        data = input_bytes(caller, pin)
        total += len(data)
        if total > MAX_INPUT:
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
    seen = set() if seen is None else seen
    if action.pk in seen or len(seen) >= 64:
        raise InputValidationError("Workspace source lineage exceeds its authority bound")
    seen.add(action.pk)
    names = set()
    for item in action.result["plan"]["inputs"]:
        names.add("read_project_records")
        if item["reference"].startswith("cell:"):
            names.add("query_dataset_version")
        elif item["reference"].startswith("agent_artifact:"):
            names.add("inspect_agent_artifact")
            artifact = (
                AgentArtifact.objects.select_related("owner_action__run__task")
                .filter(
                    pk=item["reference"].partition(":")[2], project_id=action.run.task.project_id
                )
                .first()
            )
            if artifact is None:
                raise InputValidationError("The source artifact is unavailable")
            names.update(authority_operations(artifact.owner_action, seen=seen))
        if "receipt" in item:
            names.add(item["receipt"]["operation"])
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


def validate_inputs(action, *, caller=None, seen=None, admitted=False):
    if caller is None:
        require_authority(action)
        caller = source_caller(action)
        admitted = True
    values = []
    for item in action.result["plan"]["inputs"]:
        data = input_bytes(caller, item, seen=seen, admitted=admitted)
        if len(data) != item["bytes"] or digest(data) != item["sha256"]:
            raise InputValidationError("An admitted workspace input changed")
        values.append(data)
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
    manifest = saved.get("publication")
    collected = []
    for output in action.result["plan"]["outputs"]:
        existing = next((item for item in manifest or [] if item["name"] == output["name"]), None)
        if existing and default_storage.exists(existing["file"]):
            stored_bytes(existing["file"], existing)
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
        saved.get("publication")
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
                state="failed", result={"state": "failed", "error": str(error)[:1000]}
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
    if not saved.get("stopped_at") or len(saved.get("publication", [])) != len(
        action.result["plan"]["outputs"]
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
            }
        )
    return observation.model_copy(
        update={"result": {**observation.result, "artifacts": outputs, "runtime": saved["runtime"]}}
    )


def inspect(caller, args):
    action = receipts.readable(caller, args.action)
    if action.operation != "execute_workspace":
        raise InputValidationError("Select a workspace execution")
    validate_inputs(action, caller=caller)
    saved = action.retained["workspace"]
    log = saved.get("log")
    output = None
    if log:
        data = stored_bytes(log["file"], log, limit=MAX_LOG)
        page = data[args.offset : args.offset + args.limit]
        output = {
            "base64": base64.b64encode(page).decode(),
            "sha256": log["sha256"],
            "size": log["size"],
            "offset": args.offset,
            "next_offset": args.offset + len(page) if args.offset + len(page) < len(data) else None,
        }
    return {
        "action": str(action.pk),
        "state": action.native_state,
        "execution": action.result.get("execution", action.result.get("progress")),
        "artifacts": action.result.get("artifacts", []),
        "runtime": action.retained["workspace"].get("runtime"),
        "usage": None,
        "output": output,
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
    page = data[args.offset : args.offset + args.limit]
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
        "base64": base64.b64encode(page).decode(),
        "offset": args.offset,
        "next_offset": args.offset + len(page) if args.offset + len(page) < len(data) else None,
    }


def check_acceptance(caller, action, request):
    stamps = {}
    refs = []
    for item in action.result.get("artifacts", []):
        artifact, _ = artifact_bytes(caller, item["reference"].split(":", 1)[1])
        refs.append(item["reference"])
        stamps[item["reference"]] = artifact.sha256
    return findings.completed_native(
        caller,
        action,
        request,
        NativeObservation(state="succeeded", result=action.result),
        {"artifact": refs},
        stamps=stamps,
    )


def inspect_output(caller, action, reference):
    if reference not in {item["reference"] for item in action.result.get("artifacts", [])}:
        raise InputValidationError("The artifact does not belong to this execution")
    artifact, _ = artifact_bytes(caller, reference.partition(":")[2])
    return findings.OutputInspection(
        reference=reference,
        fingerprint=artifact.sha256,
        projection=inspect_artifact(caller, Artifact(artifact=artifact.pk)),
    )


def saved_outputs(caller, result):
    for item in result.get("artifacts", []):
        artifact_bytes(caller, item["reference"].partition(":")[2])
    return result


OPERATIONS = (
    Operation(
        "execute_workspace",
        "Run offline Python against pinned inputs. Dataset inputs are Parquet under data/<path>; receipt inputs are JSON. Declare report, table, JSON, code or binary outputs. Retains immutable files; does not publish datasets or models.",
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
        acceptance_validators=("artifact.retained.v1",),
        check_acceptance=check_acceptance,
        inspect_output=inspect_output,
        project_saved_read=saved_outputs,
        receipt_fields=("state", "execution", "artifacts", "runtime"),
        artifact_fields=("artifacts",),
        output_kinds=("artifact",),
        outputs=lambda result: {
            "artifact": [item["reference"] for item in result.get("artifacts", [])]
        },
    ),
    Operation(
        "inspect_workspace",
        "Inspect an authorized workspace execution, retained artifacts and bounded log byte pages.",
        ExecutionPage,
        inspect,
        Inspection,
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
        "Read a bounded byte page from a retained artifact. Base64 bytes and next_offset reconstruct the exact file.",
        Artifact,
        inspect_artifact,
        ArtifactContent,
    ),
)
