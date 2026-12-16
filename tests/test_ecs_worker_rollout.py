"""A release must update worker commands and prove the new consumer is healthy."""

import copy

import pytest

from scripts import deploy_ecs
from scripts.deploy_ecs import (
    detach_options,
    migration_request,
    render_task_definition,
    service_ready,
)

pytestmark = pytest.mark.covers("topology")


@pytest.fixture
def definition():
    return {
        "family": "celery-batch-worker",
        "revision": 6,
        "taskDefinitionArn": "arn:aws:ecs:eu-west-1:123:task-definition/celery-batch-worker:6",
        "status": "ACTIVE",
        "requiresAttributes": [],
        "compatibilities": ["FARGATE"],
        "cpu": "4096",
        "memory": "8192",
        "networkMode": "awsvpc",
        "requiresCompatibilities": ["FARGATE"],
        "taskRoleArn": "arn:aws:iam::123:role/app",
        "executionRoleArn": "arn:aws:iam::123:role/exec",
        "volumes": [{"name": "data", "efsVolumeConfiguration": {"fileSystemId": "fs-123"}}],
        "containerDefinitions": [
            {
                "name": "celery-batch-worker",
                "image": "123.dkr.ecr.eu-west-1.amazonaws.com/overmind-prod-app:v0.1.0",
                "command": ["celery", "-A", "overbae", "worker", "-Q", "batch"],
                "secrets": [
                    {
                        "name": "DATABASE_URL",
                        "valueFrom": "arn:aws:secretsmanager:eu-west-1:123:secret:database",
                    }
                ],
                "environment": [{"name": "KEEP", "value": "yes"}],
                "mountPoints": [{"sourceVolume": "data", "containerPath": "/data"}],
                "logConfiguration": {
                    "logDriver": "awslogs",
                    "options": {"awslogs-group": "/ecs/prod/batch", "awslogs-stream-prefix": "ecs"},
                },
                "essential": True,
                "stopTimeout": 120,
            },
            {"name": "otel", "image": "otel:stable", "command": ["collector"], "essential": False},
        ],
    }


@pytest.fixture
def service():
    return {
        "serviceName": "celery-batch-worker",
        "desiredCount": 1,
        "runningCount": 1,
        "pendingCount": 0,
        "launchType": "FARGATE",
        "platformVersion": "LATEST",
        "networkConfiguration": {
            "awsvpcConfiguration": {
                "subnets": ["subnet-a"],
                "securityGroups": ["sg-a"],
                "assignPublicIp": "DISABLED",
            }
        },
        "deploymentConfiguration": {
            "deploymentCircuitBreaker": {"enable": True, "rollback": True},
            "maximumPercent": 200,
            "minimumHealthyPercent": 100,
        },
    }


@pytest.mark.parametrize("queue", ["landing", "interactive", "io", "io_traces", "assistant"])
def test_every_release_overrides_stale_worker_command(definition, queue):
    service = "celery-traces-worker" if queue == "io_traces" else f"celery-{queue}-worker"
    definition["family"] = service
    definition["containerDefinitions"][0]["name"] = service
    rendered = render_task_definition(definition, service=service, image="repo:new")
    container = rendered["containerDefinitions"][0]
    assert container["image"] == "repo:new"
    assert container["command"][-2:] == ["-Q", queue]
    assert f"--hostname={queue}@%h" in container["command"]
    assert container["entryPoint"] == ["/usr/local/bin/worker-entrypoint.sh"]
    assert rendered["containerDefinitions"][1]["image"] == "otel:stable"


@pytest.mark.parametrize("service", ["api", "sandbox", "celery-landing-worker"])
def test_a_release_keeps_every_field_terraform_owns(definition, service):
    app = definition["containerDefinitions"][0]
    app["name"] = service
    app["healthCheck"] = {"command": ["CMD", "terraform"], "interval": 30}
    app["linuxParameters"] = {"initProcessEnabled": True}
    app["environment"].append({"name": "MCP_SERVER_URL", "value": "https://terraform/api/mcp/"})
    definition["volumes"].append({"name": "workshop-scratch"})
    rendered = render_task_definition(definition, service=service, image="repo:new")
    owned = {
        key: value for key, value in definition.items() if key not in deploy_ecs.READ_ONLY_FIELDS
    }
    kept = {key: value for key, value in rendered.items() if key != "containerDefinitions"}
    assert kept == {key: value for key, value in owned.items() if key != "containerDefinitions"}
    container = rendered["containerDefinitions"][0]
    for key in ("healthCheck", "linuxParameters", "environment", "stopTimeout", "mountPoints"):
        assert container[key] == app[key]


def test_migration_cannot_start_http_server(definition, service):
    definition["containerDefinitions"][0]["name"] = "api"
    request = migration_request(
        definition, service, task_definition="new:7", cluster="test-cluster"
    )
    override = request["overrides"]["containerOverrides"][0]
    assert override["command"] == ["python", "manage.py", "migrate", "--noinput"]
    assert {entry["name"]: entry["value"] for entry in override["environment"]}[
        "RUN_DB_BOOTSTRAP"
    ] == "0"
    assert (
        request["count"] == 1 and request["networkConfiguration"] == service["networkConfiguration"]
    )


def test_running_container_without_health_or_current_revision_is_not_ready():
    service = {
        "desiredCount": 1,
        "runningCount": 1,
        "pendingCount": 0,
        "deployments": [
            {"status": "PRIMARY", "taskDefinition": "new:7", "rolloutState": "COMPLETED"}
        ],
    }
    task = {"lastStatus": "RUNNING", "taskDefinitionArn": "new:7", "healthStatus": "HEALTHY"}
    assert service_ready(service, [task], task_definition="new:7")
    assert not service_ready(
        service, [{**task, "healthStatus": "UNKNOWN"}], task_definition="new:7"
    )
    assert not service_ready(
        service, [{**task, "taskDefinitionArn": "old:6"}], task_definition="new:7"
    )
    assert not service_ready({**service, "desiredCount": 0}, [], task_definition="new:7")


def test_migration_selects_api_even_when_an_essential_sidecar_is_first(definition, service):
    app = definition["containerDefinitions"][0]
    app["name"] = "api"
    sidecar = {"name": "essential-sidecar", "image": "sidecar:stable", "essential": True}
    definition["containerDefinitions"] = [sidecar, app]
    request = migration_request(
        definition, service, task_definition="api:7", cluster="test-cluster"
    )
    assert [item["name"] for item in request["overrides"]["containerOverrides"]] == ["api"]
    assert definition["containerDefinitions"][0] == sidecar


def test_migration_refuses_a_task_definition_without_the_api_container(definition, service):
    with pytest.raises(ValueError, match="api"):
        migration_request(definition, service, task_definition="wrong:7", cluster="test-cluster")


def test_a_release_builds_on_the_latest_revision_of_the_family(monkeypatch, definition):
    """Terraform registers env, secret and role changes as new revisions without moving
    the service, so a release copied from the service's pinned revision would drop them."""
    latest = {
        **copy.deepcopy(definition),
        "revision": 9,
        "taskRoleArn": "arn:aws:iam::123:role/latest",
    }
    latest["containerDefinitions"][0]["environment"] = [{"name": "FROM", "value": "terraform"}]
    revisions = {definition["taskDefinitionArn"]: definition, "celery-batch-worker": latest}
    registered = []

    def fake_aws(*args, payload=None):
        if args[:2] == ("ecs", "describe-services"):
            return {"services": [{"taskDefinition": definition["taskDefinitionArn"]}]}
        if args[:2] == ("ecs", "describe-task-definition"):
            return {"taskDefinition": revisions[args[-1]]}
        registered.append(payload)
        return {"taskDefinition": {**payload, "taskDefinitionArn": "celery-batch-worker:10"}}

    monkeypatch.setattr(deploy_ecs, "aws", fake_aws)
    deploy_ecs.register("test-cluster", "celery-batch-worker", "repo:new")
    [release] = registered
    assert release["taskRoleArn"] == "arn:aws:iam::123:role/latest"
    assert release["containerDefinitions"][0]["environment"] == [
        {"name": "FROM", "value": "terraform"}
    ]
    assert release["containerDefinitions"][0]["image"] == "repo:new"


def test_document_parser_runs_the_reviewed_sandbox_command(definition):
    definition["containerDefinitions"][0]["name"] = "sandbox"
    rendered = render_task_definition(definition, service="sandbox", image="repo:new")
    assert rendered["containerDefinitions"][0]["command"] == ["python", "-m", "sandbox"]


def test_collector_release_moves_the_collector_image_and_keeps_terraform_commands(definition):
    definition["family"] = "overmind-staging-collector"
    definition["containerDefinitions"] = [
        {
            "name": "collector",
            "image": "repo:old",
            "command": ["/usr/local/bin/server"],
            "environment": [{"name": "OTEL_LISTEN_ADDR", "value": "0.0.0.0:4318"}],
            "essential": True,
        },
    ]
    rendered = render_task_definition(definition, service="collector", image="repo:new")
    [collector] = rendered["containerDefinitions"]
    assert collector["image"] == "repo:new"
    assert collector["command"] == ["/usr/local/bin/server"]
    assert collector["environment"] == [{"name": "OTEL_LISTEN_ADDR", "value": "0.0.0.0:4318"}]
    assert "entryPoint" not in collector


def test_collector_release_moves_a_sidecar_still_on_the_task(definition):
    definition["family"] = "collector"
    definition["containerDefinitions"] = [
        {
            "name": "collector",
            "image": "repo:old",
            "command": ["/usr/local/bin/server"],
            "essential": True,
        },
        {
            "name": "caddy",
            "image": "repo:old",
            "command": [
                "caddy",
                "run",
                "--config",
                "/etc/caddy/Caddyfile",
                "--adapter",
                "caddyfile",
            ],
            "essential": True,
        },
    ]
    rendered = render_task_definition(definition, service="collector", image="repo:new")
    images = {item["name"]: item["image"] for item in rendered["containerDefinitions"]}
    assert images == {"collector": "repo:new", "caddy": "repo:new"}
    assert rendered["containerDefinitions"][1]["command"][0] == "caddy"


def test_collector_release_detaches_the_balancer_once_the_sidecar_is_gone(definition):
    service = {"loadBalancers": [{"containerName": "caddy", "containerPort": 8080}]}
    sidecar = [{"name": "collector"}, {"name": "caddy"}]
    assert detach_options(service, {"containerDefinitions": sidecar}) == []
    assert detach_options(service, {"containerDefinitions": sidecar[:1]}) == [
        "--load-balancers",
        "[]",
    ]


def test_edge_release_moves_the_image_and_keeps_the_caddy_command(definition):
    definition["family"] = "edge"
    definition["containerDefinitions"] = [
        {
            "name": "edge",
            "image": "repo:old",
            "command": [
                "caddy",
                "run",
                "--config",
                "/etc/caddy/Caddyfile",
                "--adapter",
                "caddyfile",
            ],
            "essential": True,
        }
    ]
    rendered = render_task_definition(definition, service="edge", image="repo:new")
    [edge] = rendered["containerDefinitions"]
    assert edge["image"] == "repo:new"
    assert edge["command"][0] == "caddy"
    assert "entryPoint" not in edge


def test_dedicated_workshop_controller_has_no_deployable_command(definition):
    definition["containerDefinitions"][0]["name"] = "workshop-runner"
    with pytest.raises(ValueError, match="No reviewed command"):
        render_task_definition(definition, service="workshop-runner", image="repo:new")


def test_migrate_waits_past_ten_minutes_for_a_running_migration(monkeypatch, definition, service):
    definition["containerDefinitions"][0]["name"] = "api"
    polls = iter(["RUNNING"] * 120 + ["STOPPED"])

    def fake_aws(*args, payload=None):
        if args[:2] == ("ecs", "run-task"):
            return {"tasks": [{"taskArn": "migration"}]}
        status = next(polls)
        return {"tasks": [{"lastStatus": status, "containers": [{"name": "api", "exitCode": 0}]}]}

    monkeypatch.setattr(deploy_ecs, "preflight", lambda cluster: None)
    monkeypatch.setattr(deploy_ecs, "register", lambda *_: (service, definition))
    monkeypatch.setattr(deploy_ecs, "aws", fake_aws)
    monkeypatch.setattr(deploy_ecs.time, "sleep", lambda seconds: None)
    deploy_ecs.migrate("test", "repo:new")
    assert next(polls, "done") == "done"


def test_deploy_does_not_guess_capacity_for_a_service_scaled_to_zero(monkeypatch):
    monkeypatch.setattr(deploy_ecs, "describe_service", lambda cluster, name: {"desiredCount": 0})
    with pytest.raises(ValueError, match="scaled to zero"):
        deploy_ecs.deploy("test", "api", "repo:new")


def test_preflight_refuses_a_consumer_missing_its_container(monkeypatch):
    def aws(*args, **kwargs):
        name = args[-1].split(":")[0]
        containers = [] if name == "sandbox" else [{"name": name}]
        return {"taskDefinition": {"containerDefinitions": containers}}

    monkeypatch.setattr(
        deploy_ecs,
        "describe_service",
        lambda cluster, name: {"taskDefinition": name + ":1", "desiredCount": 1},
    )
    monkeypatch.setattr(deploy_ecs, "aws", aws)
    with pytest.raises(ValueError, match="Missing sandbox container"):
        deploy_ecs.preflight("test")


def test_preflight_refuses_a_consumer_without_capacity(monkeypatch):
    monkeypatch.setattr(deploy_ecs, "describe_service", lambda cluster, name: {"desiredCount": 0})
    with pytest.raises(ValueError, match="no configured capacity"):
        deploy_ecs.preflight("test")
