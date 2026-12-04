import os
import re
import uuid
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone
from temporalio.exceptions import ApplicationError

from agent_runtime.container_runtime import ContainerRuntime
from agent_runtime.research_disposition import TRANSPORT_UNAVAILABLE
from agent_runtime.runtime_transport import RuntimeUnavailableError
from overbae.core.errors import InputValidationError
from overbae.models import ResearchAgent, ResearchAssignment, ResearchEvent
from overbae.services import (
    experiment_operator,
    research,
    research_agent,
    research_runtime,
    research_science,
    research_team,
)


def load(identifier):
    return ResearchAgent.objects.select_related(
        "assignment__project", "assignment__created_by", "assignment__context"
    ).get(pk=identifier)


def locked_current(agent):
    research_science.experiment_for(agent.assignment, lock=True)
    assignment = ResearchAssignment.objects.select_for_update().get(pk=agent.assignment_id)
    current = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
    current.assignment = assignment
    return current


def owns(current, previous):
    return (
        current.execution_epoch == previous.execution_epoch
        and current.lease == previous.lease
        and current.checkpoint_manifest.get("launch") == previous.checkpoint_manifest.get("launch")
    )


def admitted(agent):
    return (
        agent.assignment.state == "running"
        and agent.state not in research.TERMINAL
        and agent.lease_expires_at
        and agent.lease_expires_at > timezone.now()
        and agent.assignment.deadline > timezone.now()
        and research.authorized(agent.assignment)
    )


def waiting(agent):
    if agent.state != "waiting" or research_runtime.pending_messages(agent):
        return False
    question = agent.wake.get("question")
    if question:
        return not agent.assignment.events.filter(
            kind="question_answered", payload__question=question
        ).exists()
    after = agent.wake.get("after")
    return bool(
        after
        and datetime.fromisoformat(after) > timezone.now()
        and agent.wake.get("evidence")
        == research_agent.evidence_identity(research_agent.evidence(agent))
    )


def validate_container(agent, container):
    if container is None:
        return
    launch = agent.checkpoint_manifest["launch"]
    mounts = {
        item["Name"]: item["Destination"]
        for item in container["Mounts"]
        if item["Type"] == "volume"
    }
    labels = container["Config"].get("Labels") or {}
    if (
        container["Image"] != launch["image"]
        or mounts != launch["volumes"]
        or any(labels.get(key) != value for key, value in launch["labels"].items())
        or container["HostConfig"]["NetworkMode"] != launch["network"]
        or not container["HostConfig"]["ReadonlyRootfs"]
        or container["Config"]["User"] != "10001:10001"
    ):
        raise InputValidationError("The retained executor identity does not match its container")


def runtime_dependencies(runtime, release):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", release):
        raise InputValidationError("Select an immutable executor image")
    image = runtime.request("GET", f"/images/{release}/json")
    history = runtime.request("GET", f"/images/{release}/history")
    layers = image["RootFS"]["Layers"]
    steps = [step for step in reversed(history) if step.get("Size", 0) > 0]
    boundaries = [
        index
        for index, step in enumerate(steps)
        if step["CreatedBy"].startswith("COPY agent_runtime /opt/runtime/agent_runtime")
    ]
    if image["Id"] != release or len(steps) != len(layers) or len(boundaries) != 1:
        raise InputValidationError("Cannot verify the executor dependency layers")
    boundary = boundaries[0]
    if not boundary:
        raise InputValidationError("The executor has no retained dependency layers")
    license_copy = (
        "COPY docker/research/OPENHANDS-LICENSE /opt/runtime/OPENHANDS-LICENSE # buildkit"
    )
    if any(
        step["CreatedBy"] not in {license_copy, "WORKDIR /opt/runtime"}
        for step in steps[boundary + 1 :]
    ):
        raise InputValidationError(
            "The executor modifies its environment after copying runtime source"
        )
    return {
        "layers": [
            "runtime-source"
            if index == boundary
            else "runtime-license"
            if step["CreatedBy"] == license_copy
            else layers[index]
            for index, step in enumerate(steps)
        ],
        "steps": [step["CreatedBy"] for step in history],
        "architecture": image["Architecture"],
        "os": image["Os"],
        "configuration": {
            key: image["Config"].get(key) for key in ("User", "Entrypoint", "WorkingDir", "Env")
        },
    }


def upgrade_runtime(agent_id, *, conversation, release, replacement, epoch, reason):
    if not reason.strip() or len(reason) > 2000 or release == replacement:
        raise InputValidationError("Supply a different runtime and a bounded recovery reason")
    runtime = ContainerRuntime(os.environ.get("RESEARCH_DOCKER_SOCKET", "/var/run/docker.sock"))
    dependencies = runtime_dependencies(runtime, release)
    if dependencies != runtime_dependencies(runtime, replacement):
        raise InputValidationError("Runtime recovery requires identical SDK dependency layers")
    with transaction.atomic():
        agent = locked_current(load(agent_id))
        payload = {
            "conversation": str(conversation),
            "from_release": release,
            "to_release": replacement,
            "from_epoch": epoch,
            "to_epoch": epoch + 1,
            "reason": reason,
            "dependencies": dependencies,
        }
        if (
            agent.sdk_release == replacement
            and agent.execution_epoch == epoch + 1
            and agent.assignment.state == "blocked"
            and agent.assignment.events.filter(
                agent=agent, kind="runtime_upgraded", payload=payload
            ).exists()
        ):
            return
        if (
            agent.parent_id is not None
            or agent.assignment.state != "blocked"
            or agent.state not in research.TERMINAL
            or str(agent.sdk_conversation_id) != str(conversation)
            or agent.sdk_release != release
            or agent.execution_epoch != epoch
            or (agent.lease_expires_at and agent.lease_expires_at > timezone.now())
        ):
            raise InputValidationError("Recovery requires the exact blocked idle lead and epoch")
        research_runtime.conversation_contract(agent)
        launch = agent.checkpoint_manifest.get("launch", {})
        expected_volumes = {
            f"overmind-research-state-{agent.sdk_conversation_id}": "/state",
            f"overmind-research-work-{agent.sdk_conversation_id}": "/work",
        }
        if launch.get("image") != release or launch.get("volumes") != expected_volumes:
            raise InputValidationError("The retained executor does not own this conversation")
        container = runtime.inspect(launch["name"])
        validate_container(agent, container)
        if container is None or any(
            container["State"].get(key) for key in ("Running", "Restarting", "Paused")
        ):
            raise InputValidationError("Confirm the previous executor has exited before recovery")
        agent.sdk_release = replacement
        agent.checkpoint_manifest["runtime_contract"]["release"] = replacement
        agent.execution_epoch += 1
        agent.lease = agent.lease_expires_at = None
        agent.save(
            update_fields=[
                "sdk_release",
                "checkpoint_manifest",
                "execution_epoch",
                "lease",
                "lease_expires_at",
            ]
        )
        ResearchEvent.objects.create(
            assignment=agent.assignment, agent=agent, kind="runtime_upgraded", payload=payload
        )


@transaction.atomic
def start_launch(agent, runtime, endpoint):
    current = locked_current(agent)
    if (
        not owns(current, agent)
        or not admitted(current)
        or not research_team.lease_matches(current, agent.lease)
    ):
        return {"state": "wait", "seconds": 5}
    launch = current.checkpoint_manifest["launch"]
    container = runtime.inspect(launch["name"])
    validate_container(current, container)
    if container is None:
        runtime.create(
            name=launch["name"],
            image=launch["image"],
            command=["-m", "agent_runtime.openhands_runner"],
            volumes=launch["volumes"],
            network=launch["network"],
            labels=launch["labels"],
            environment=[
                f"RESEARCH_API_URL={endpoint}",
                f"RESEARCH_RUNTIME_TOKEN={research_runtime.token(current)}",
                f"RESEARCH_RESUME={int(current.projected_event_sequence > 0)}",
            ],
        )
    runtime.start(launch["name"])
    return {"state": "wait", "seconds": 5}


def advance(identifier):
    runtime = ContainerRuntime(os.environ.get("RESEARCH_DOCKER_SOCKET", "/var/run/docker.sock"))
    agent = load(identifier)
    launch = agent.checkpoint_manifest.get("launch")
    if launch:
        container = runtime.inspect(launch["name"])
        validate_container(agent, container)
        active = container and container["State"]["Running"]
        if active:
            with transaction.atomic():
                current = locked_current(agent)
                if not owns(current, agent) or admitted(current):
                    return {"state": "wait", "seconds": 5}
                runtime.stop([launch["name"]])
                agent = current
        valid = admitted(agent)
        retired = agent.checkpoint_manifest.get("retired_launch") == launch["name"]
        if container and container["State"]["Status"] == "created" and valid and not retired:
            return start_launch(agent, runtime, os.environ["RESEARCH_SDK_API_URL"])
        interrupted = active or retired
        exit_code = container["State"].get("ExitCode", 0) if container and not interrupted else 0
        unavailable = exit_code == TRANSPORT_UNAVAILABLE
        failed_exit = bool(exit_code)
        failures = (
            agent.checkpoint_manifest.get("consecutive_failures", 0) + (not unavailable)
            if failed_exit
            else 0
        )
        if (
            failures >= 3
            and agent.assignment.state == "running"
            and agent.state not in research.TERMINAL
        ):
            return failed(agent, "The OpenHands executor failed after three recovery attempts")
        with transaction.atomic():
            current = locked_current(agent)
            if not owns(current, agent):
                return {"state": "wait", "seconds": 5}
            retained = runtime.inspect(launch["name"])
            validate_container(current, retained)
            if retained and retained["State"]["Running"]:
                return {"state": "wait", "seconds": 5}
            current.lease = None
            current.lease_expires_at = None
            current.checkpoint_manifest = {
                **current.checkpoint_manifest,
                "launch": None,
                "retired_launch": None,
                "consecutive_failures": failures,
            }
            current.save(update_fields=["lease", "lease_expires_at", "checkpoint_manifest"])
            # An operator takes one turn per wake. One that ended its turn without calling
            # wait stands by against what the turn was shown, instead of starting another.
            if not interrupted and not failed_exit and launch.get("evidence"):
                experiment_operator.stand_by(current, launch["evidence"])
        if unavailable:
            return {"state": "wait", "seconds": 15}
        agent = load(identifier)
    if agent.assignment.state != "running" or agent.state in research.TERMINAL:
        return {"state": "end"}
    if not research.authorized(agent.assignment) or agent.assignment.deadline <= timezone.now():
        research_agent.reconcile(research.stop(agent.assignment))
        return {"state": "end"}
    if agent.sdk_conversation_id is None and agent.actions.filter(tool="model").exists():
        return failed(agent, "This previous-runtime conversation requires explicit migration")
    if waiting(agent):
        return {"state": "wait", "seconds": 15}
    image = agent.sdk_release or os.environ.get("RESEARCH_SDK_IMAGE", "")
    network = os.environ.get("RESEARCH_SDK_NETWORK", "")
    endpoint = os.environ.get("RESEARCH_SDK_API_URL", "")
    if not image.startswith("sha256:") or not network or not endpoint:
        raise InputValidationError(
            "Configure the immutable OpenHands image, network and internal API endpoint"
        )
    with transaction.atomic():
        research_science.experiment_for(agent.assignment, lock=True)
        current = research_agent.lease(identifier)
        if current is None:
            return {"state": "wait", "seconds": 5}
        new_conversation = current.sdk_conversation_id is None
        current.sdk_conversation_id = current.sdk_conversation_id or uuid.uuid4()
        if current.sdk_release and current.sdk_release != image:
            raise InputValidationError("The retained SDK image requires an explicit migration")
        current.sdk_release = image
        if new_conversation:
            research_runtime.initialize_contract(current)
        current.execution_epoch += 1
        current.state = "ready"
        current.lease_expires_at = timezone.now() + timedelta(seconds=240)
        launch = {
            "name": f"overmind-research-{current.pk}-{current.execution_epoch}",
            "image": image,
            "network": network,
            "volumes": {
                f"overmind-research-state-{current.sdk_conversation_id}": "/state",
                f"overmind-research-work-{current.sdk_conversation_id}": "/work",
            },
            "labels": {
                "overmind.agent": str(current.pk),
                "overmind.epoch": str(current.execution_epoch),
            },
            **(
                {"evidence": research_agent.evidence_identity(research_agent.evidence(current))}
                if experiment_operator.is_operator(current.assignment)
                else {}
            ),
        }
        current.checkpoint_manifest = {**current.checkpoint_manifest, "launch": launch}
        current.save(
            update_fields=[
                "sdk_conversation_id",
                "sdk_release",
                "execution_epoch",
                "state",
                "lease_expires_at",
                "checkpoint_manifest",
            ]
        )
    try:
        with research_team.turn(current):
            research_agent.observe(current)
        return start_launch(current, runtime, endpoint)
    except Exception as error:
        if isinstance(error, RuntimeUnavailableError):
            raise
        raise ApplicationError(
            "Research launch failed", current.execution_epoch, type=type(error).__name__
        ) from error


@transaction.atomic
def failed(agent, message):
    research_science.experiment_for(agent.assignment, lock=True)
    assignment = ResearchAssignment.objects.select_for_update().get(pk=agent.assignment_id)
    current = ResearchAgent.objects.select_for_update().get(pk=agent.pk)
    if not owns(current, agent):
        return {"state": "wait", "seconds": 5}
    if assignment.state == "running":
        assignment.state = "blocked"
        assignment.result = {**assignment.result, "reason": "sdk_runtime_failed", "error": message}
        assignment.save(update_fields=["state", "result"])
        current.lease = None
        current.lease_expires_at = None
        current.save(update_fields=["lease", "lease_expires_at"])
        research.event(assignment, "blocked", assignment.result, current)
    return {"state": "end"}
