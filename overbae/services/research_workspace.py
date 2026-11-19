import base64
import hashlib
import json
import logging
import os
from contextlib import suppress
from datetime import timedelta
from pathlib import Path

import modal
from django.db import transaction
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import ResearchAction, ResearchAgent
from overbae.services import provider_pricing, research

APP = "overmind-research-workspace"
ROOT = "/workspace"
MAX_FILE = 10 * 1024 * 1024
MAX_INPUT = 256 * 1024 * 1024
logger = logging.getLogger(__name__)


def image():
    return (
        modal.Image.debian_slim(python_version="3.13")
        .pip_install_from_requirements(
            str(Path(__file__).resolve().parents[2] / "docker/workshop/requirements.txt")
        )
        .add_local_python_source("agent_runtime", copy=True)
    )


def environment():
    return os.environ.get("MODAL_ENVIRONMENT", "main")


def existing(agent):
    saved = agent.workspace
    if not saved.get("sandbox") or saved.get("stopped_at"):
        return None
    sandbox = modal.Sandbox.from_id(saved["sandbox"])
    return sandbox if sandbox.poll() is None else None


def terminate(sandbox):
    code = sandbox.poll()
    if code is None:
        # A lease can expire between poll and terminate; its exit is still observable.
        with suppress(modal.exception.SandboxTimeoutError):
            sandbox.terminate(wait=True)
        code = sandbox.poll()
    return code


def rpc(sandbox, payload=None, *, operation="request"):
    arguments = ["python", "-m", "agent_runtime.session", "--root", ROOT, operation]
    if payload is not None:
        arguments += ["--payload", base64.b64encode(json.dumps(payload).encode()).decode()]
    process = sandbox.exec(*arguments, timeout=60)
    output = process.stdout.read()
    error = process.stderr.read()
    if process.wait() != 0:
        raise InputValidationError("Research workspace request failed: " + error[-1000:])
    return json.loads(output)


def checkpoint(agent, sandbox, *, covered):
    agent.refresh_from_db()
    saved = agent.workspace
    if (
        saved.get("sandbox") != sandbox.object_id
        or saved.get("initialization_pending")
        or (saved.get("snapshot") or {}).get("covered") == covered
    ):
        return
    remaining = int((agent.assignment.deadline - timezone.now()).total_seconds())
    if remaining < 60:
        return
    try:
        if rpc(sandbox, {"operation": "health"}).get("active"):
            return
        size = sandbox.exec("du", "-sb", ROOT, timeout=30)
        size_text = size.stdout.read()
        if size.wait() or int(size_text.split()[0]) > 1024 * 1024 * 1024:
            raise InputValidationError("Workspace exceeds the 1 GiB persistence limit")
        if agent.assignment.events.filter(kind="workspace_checkpoint").count() >= 200:
            raise InputValidationError("Workspace checkpoint count is exhausted")
        snapshot = sandbox.snapshot_directory(ROOT, timeout=55, ttl=remaining)
        record = {
            "image": snapshot.object_id,
            "covered": covered,
            "created_at": timezone.now().isoformat(),
            "expires_at": agent.assignment.deadline.isoformat(),
            "workspace_bytes": int(size_text.split()[0]),
            "python_state": "fresh kernel on restore",
        }
        with transaction.atomic():
            current = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
            if current.workspace.get("sandbox") != sandbox.object_id:
                return
            current.workspace = {**current.workspace, "snapshot": record}
            current.save(update_fields=["workspace"])
            research.event(agent.assignment, "workspace_checkpoint", record, agent)
    except Exception as exc:
        logger.warning("Research workspace persistence failed: %s", type(exc).__name__)
        research.event(
            agent.assignment,
            "workspace_checkpoint_failed",
            {
                "covered": covered,
                "error_type": type(exc).__name__,
                "previous_snapshot_retained": bool(saved.get("snapshot")),
            },
            agent,
        )


def attach(agent):
    agent.refresh_from_db()
    saved = agent.workspace
    sandbox = existing(agent)
    if sandbox is not None:
        if not saved.get("initialization_pending"):
            rpc(sandbox, operation="ensure")
            return sandbox
        # No user operation was admitted before initialization completed.
        code = terminate(sandbox)
        if code is None:
            raise InputValidationError("Workspace termination is still unconfirmed")
        research.complete(
            agent.actions.get(pk=saved["lease"]),
            {**saved, "exit_code": code, "stopped_at": timezone.now().isoformat()},
        )
        research.event(
            agent.assignment,
            "workspace_init_restarted",
            {"sandbox": sandbox.object_id, "snapshot": saved.get("snapshot")},
            agent,
        )
    with transaction.atomic():
        agent = (
            ResearchAgent.objects.select_for_update().select_related("assignment").get(pk=agent.pk)
        )
        saved = agent.workspace
        generation = saved.get("generation", 0)
        if not saved or saved.get("sandbox"):
            generation += 1
            policy = agent.assignment.specification["budget"]
            completion = not agent.parent_id and bool(
                agent.assignment.result.get("selection_locked")
            )
            seconds = min(
                policy["workspace_seconds"],
                research.allowance(agent.assignment)["remaining_seconds"],
                300 if completion else policy["workspace_seconds"],
            )
            if seconds < 60:
                raise InputValidationError(
                    "Insufficient time remains to start a research workspace"
                )
            card = provider_pricing.current_rates()
            rates = card["rates"]
            try:
                hourly = 2 * float(rates["cpu_hour_cost_sandbox"]) + 4 * float(
                    rates["mem_gib_hour_cost_sandbox"]
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise InputValidationError("Research workspace pricing is unavailable") from exc
            action = research.claim(
                agent,
                f"workspace:{generation}",
                "workspace_lease",
                {"seconds": seconds, "generation": generation},
                hourly * seconds / 3600 / 0.8,
            )
            if action.state == "denied":
                raise InputValidationError(action.result["error"])
            saved = {
                "snapshot": saved.get("snapshot"),
                "generation": generation,
                "lease": str(action.pk),
                "seconds": seconds,
                "name": f"research-{agent.pk}-{generation}",
                "environment": environment(),
                "expires_at": (timezone.now() + timedelta(seconds=seconds)).isoformat(),
                "rate_card": card,
                "creation_started": False,
                "initialization_pending": True,
            }
            agent.workspace = saved
            agent.save(update_fields=["workspace"])
            action.result = saved
            action.save(update_fields=["result"])
    app = modal.App.lookup(APP, create_if_missing=True, environment_name=saved["environment"])
    try:
        sandbox = modal.Sandbox.from_name(APP, saved["name"], environment_name=saved["environment"])
    except modal.exception.NotFoundError:
        if saved["creation_started"]:
            raise InputValidationError(
                "Workspace creation acknowledgement is unknown; reconcile the saved lease before creating another"
            ) from None
        saved["creation_started"] = True
        ResearchAgent.objects.filter(pk=agent.pk).update(workspace=saved)
        ResearchAction.objects.filter(pk=saved["lease"]).update(result=saved, state="running")
        sandbox = modal.Sandbox.create(
            "sleep",
            str(saved["seconds"]),
            app=app,
            name=saved["name"],
            image=image(),
            cpu=(2, 2),
            memory=(4096, 4096),
            timeout=saved["seconds"],
            block_network=True,
            secrets=[],
            include_oidc_identity_token=False,
        )
    saved["sandbox"] = sandbox.object_id
    ResearchAgent.objects.filter(pk=agent.pk).update(workspace=saved)
    ResearchAction.objects.filter(pk=saved["lease"]).update(result=saved, state="running")
    if saved.get("snapshot"):
        sandbox.mount_image(ROOT, modal.Image.from_id(saved["snapshot"]["image"]))
        cleanup = sandbox.exec(
            "python",
            "-c",
            "from pathlib import Path; p=Path('/workspace/.session/kernel.json'); p.unlink(missing_ok=True)",
            timeout=30,
        )
        if cleanup.wait():
            raise InputValidationError("The restored workspace kernel could not be reset")
    rpc(sandbox, operation="ensure")
    with transaction.atomic():
        current = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
        if current.workspace.get("sandbox") != sandbox.object_id:
            raise InputValidationError("Workspace initialization was superseded")
        current.workspace = {**current.workspace, "initialization_pending": False}
        current.save(update_fields=["workspace"])
    return sandbox


def read(agent, path):
    result = rpc(attach(agent), {"operation": "read", "path": path}, operation="file")
    data = base64.b64decode(result["base64"], validate=True)
    if len(data) > MAX_FILE:
        raise InputValidationError("Research file exceeds the transfer limit")
    return data


def stage(agent, path, data, *, sandbox=None):
    if len(data) > MAX_INPUT:
        raise InputValidationError("Research input exceeds the transfer limit")
    sandbox = sandbox if sandbox is not None else attach(agent)
    # The root-owned transfer creates immutable inputs outside the kernel's writable directory.
    destination = f"{ROOT}/inputs/{path}"
    if not path or path.startswith("/") or ".." in Path(path).parts:
        raise InputValidationError("Input paths must be relative")
    digest = hashlib.sha256(data).hexdigest()
    temporary = ROOT + "/.session/transfer-" + digest
    sandbox.filesystem.write_bytes(data, temporary)
    code = "import hashlib,json,pathlib,sys; p=pathlib.Path(sys.argv[1]); t=pathlib.Path(sys.argv[2]); d=t.read_bytes(); assert hashlib.sha256(d).hexdigest()==sys.argv[3]; p.parent.mkdir(parents=True,exist_ok=True); assert not p.exists() or p.read_bytes()==d, 'Input identity conflict'; t.replace(p); p.chmod(0o444); print(json.dumps({'path':str(p),'sha256':sys.argv[3],'bytes':len(d)}))"
    process = sandbox.exec("python", "-c", code, destination, temporary, digest, timeout=60)
    output = process.stdout.read()
    if process.wait() != 0:
        raise InputValidationError("Research input transfer failed")
    return json.loads(output)


def stage_artifact(agent, identifier, *, fingerprint=None, sandbox=None):
    artifact = research.accessible_artifact(agent.assignment, identifier)
    data = research.artifact_bytes(artifact, limit=MAX_FILE)
    if fingerprint is not None and fingerprint != artifact.sha256:
        raise InputValidationError("The connected artifact differs from its retained identity")
    return stage(agent, f"artifacts/{artifact.pk}.bin", data, sandbox=sandbox)


def validate_write_progress(action, request):
    if request.operation != "write":
        return
    previous = list(
        action.agent.actions.filter(state="completed", created_at__lt=action.created_at)
        .exclude(pk=action.pk)
        .exclude(tool__in=["model", "workspace_lease", "inbox", "remember"])
        .order_by("-created_at")[:2]
    )
    if len(previous) == 2 and all(
        prior.tool == "workspace"
        and prior.arguments.get("operation") == "write"
        and prior.arguments.get("path") == request.path
        for prior in previous
    ):
        raise InputValidationError(
            "This file was already written twice without new evidence. Read or validate the saved "
            "file before another revision, or retain_artifact and review it if complete. "
            "Keep the report's dated cost snapshot; authoring and review charges continue changing "
            "the ledger and are not a reason to rewrite the report."
        )


def execute(action, request, *, sandbox=None):
    validate_write_progress(action, request)
    sandbox = sandbox if sandbox is not None else attach(action.agent)
    if request.operation == "read":
        data = read(action.agent, request.path).decode()
        return {
            "path": request.path,
            "text": data[request.offset : request.offset + request.limit],
            "next_offset": request.offset + request.limit
            if len(data) > request.offset + request.limit
            else None,
        }
    if request.operation == "write":
        result = rpc(
            sandbox,
            {"operation": "write", "path": request.path, "text": request.text},
            operation="file",
        )
        checkpoint(action.agent, sandbox, covered=str(action.pk))
        return result
    if request.operation == "python":
        return rpc(
            sandbox,
            {
                "operation": "submit",
                "execution": str(action.pk),
                "code": request.code,
                "timeout": request.timeout,
            },
        )
    if request.operation in {"status", "interrupt"}:
        if request.execution is None:
            raise InputValidationError("Supply the retained execution identity")
        if not action.agent.actions.filter(
            pk=request.execution, tool="workspace", arguments__operation="python"
        ).exists():
            raise InputValidationError("This execution does not belong to this agent")
        return rpc(
            sandbox,
            {
                "operation": request.operation,
                "execution": str(request.execution),
                "offset": request.offset,
            },
        )
    return rpc(sandbox, {"operation": "reset"})


def stop(agent):
    saved = agent.workspace
    if saved.get("stopped_at"):
        return True
    if not saved.get("sandbox"):
        return not saved.get("creation_started")
    sandbox = modal.Sandbox.from_id(saved["sandbox"])
    if sandbox.poll() is None:
        checkpoint(agent, sandbox, covered=f"stop:{saved['generation']}")
        agent.refresh_from_db()
        saved = agent.workspace
    code = terminate(sandbox)
    if code is None:
        return False
    saved = {**saved, "exit_code": code, "stopped_at": timezone.now().isoformat()}
    with transaction.atomic():
        current = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
        if current.workspace.get("sandbox") == sandbox.object_id:
            current.workspace = {
                **current.workspace,
                "exit_code": code,
                "stopped_at": saved["stopped_at"],
            }
            current.save(update_fields=["workspace"])
    action = agent.actions.get(pk=saved["lease"])
    research.complete(action, saved)
    return True
