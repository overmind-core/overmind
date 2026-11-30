import os
import uuid
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from agent_runtime.container_runtime import ContainerRuntime
from overbae.core.errors import InputValidationError
from overbae.models import ResearchAgent, ResearchAssignment
from overbae.services import (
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
        if container and container["State"]["Status"] == "created" and valid:
            return start_launch(agent, runtime, os.environ["RESEARCH_SDK_API_URL"])
        failed_exit = bool(container and container["State"].get("ExitCode", 0))
        failures = (
            agent.checkpoint_manifest.get("consecutive_failures", 0) + 1 if failed_exit else 0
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
                "consecutive_failures": failures,
            }
            current.save(update_fields=["lease", "lease_expires_at", "checkpoint_manifest"])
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
    with research_team.turn(current):
        research_agent.observe(current)
    return start_launch(current, runtime, endpoint)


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
