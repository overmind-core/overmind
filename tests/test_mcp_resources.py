from __future__ import annotations

import base64
import hashlib
import json
import uuid

import pytest
from asgiref.sync import async_to_sync
from mcp import McpError, types
from mcp_fixtures import asgi_db, call_tool, mcp_context
from starlette.testclient import TestClient
from test_agent_workspaces import admitted
from test_workshop_agent import local_sandbox as local_sandbox
from test_workshop_session import session as session
from test_workshop_session import settle

from collector import seed_trace_rows
from overbae.models import (
    APIToken,
    Capability,
    Cell,
    Conversation,
    Dataset,
    DeployedModel,
    EvalMatrix,
    EvalRun,
    EvalSet,
    FinetuningJob,
    Project,
    ProjectMembership,
    ResearchExperiment,
    Span,
    User,
)
from overbae.services.mcp.context import MCPContext, bind_context
from overbae.services.mcp.resources import (
    read_resource,
    resource_list,
    resource_templates,
    safe_json,
)
from overbae.services.mcp.server import create_mcp_application
from overbae.services.platform_operations import lifecycle

pytestmark = [pytest.mark.django_db, pytest.mark.covers("mcp-surface")]


def test_agent_artifact_resource_reconstructs_exact_bytes_with_project_scoping(
    fake_llm, local_sandbox
):
    _, root = local_sandbox
    ctx, _, action = admitted(fake_llm)
    lifecycle.reconcile(action.pk)
    settle(root, str(action.pk))
    lifecycle.reconcile(action.pk)
    artifact = action.artifacts.get(name="report.txt")

    async def read(context, offset=0, view="bytes"):
        with bind_context(context):
            contents = list(
                await read_resource(
                    f"overmind://agent-artifacts/{artifact.pk}?offset={offset}&limit=7&view={view}"
                )
            )
        return json.loads(contents[0].content)

    data, offset = bytearray(), 0
    while offset is not None:
        page = async_to_sync(read)(ctx, offset)
        data.extend(base64.b64decode(page["base64"]))
        offset = page["next_offset"]
    assert hashlib.sha256(data).hexdigest() == artifact.sha256
    assert data == b"The answer is 42"
    text = async_to_sync(read)(ctx, view="text")
    assert text["content"]["text"] == "The ans" and text["content"]["next_offset"] == 7
    native = call_tool(
        "read_project_operation",
        {
            "operation": "inspect_agent_artifact",
            "parameters": {"artifact": str(artifact.pk), "view": "text", "limit": 7},
        },
        ctx,
    ).structuredContent["result"]
    assert native == text
    with pytest.raises(McpError):
        async_to_sync(read)(mcp_context())
    records = call_tool(
        "read_project_operation",
        {"operation": "read_project_records", "parameters": {"kind": "agent_artifact"}},
        ctx,
    ).structuredContent["result"]
    assert len(records["records"]) == 2
    assert f"agent_artifact:{artifact.pk}" in {row["reference"] for row in records["records"]}


def _project() -> tuple[Project, str]:
    user = User.objects.create_user(
        email=f"mcp-resource-{uuid.uuid4().hex[:8]}@test.com",
        password="pw",
        clerk_user_id=f"clerk_{uuid.uuid4().hex}",
    )
    project = Project.objects.create(name="Resources", slug=f"resources-{uuid.uuid4().hex[:8]}")
    ProjectMembership.objects.create(user=user, project=project)
    raw_key, _ = APIToken.create_for_user(user, project=project)
    return project, raw_key


def _rpc(method: str, params: dict | None = None) -> dict:
    payload = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        payload["params"] = params
    return payload


@asgi_db
@pytest.mark.parametrize(
    ("base_url", "forwarded_proto", "trust_proxy", "expected_scheme"),
    [
        ("http://testserver", None, True, "http"),
        ("https://testserver", None, True, "https"),
        ("http://testserver", "https", True, "https"),
        ("http://testserver", "https, http", True, "https"),
        ("http://testserver", "https", False, "http"),
    ],
)
def test_discovery_reports_the_connected_endpoint_and_permission_scoped_catalog(
    settings, base_url, forwarded_proto, trust_proxy, expected_scheme
):
    settings.SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if trust_proxy else None
    project, key = _project()
    headers = {"X-Api-Key": key, "Accept": "application/json"}
    if forwarded_proto:
        headers["X-Forwarded-Proto"] = forwarded_proto
    with TestClient(create_mcp_application(), base_url=base_url) as client:
        server = client.post(
            "/api/mcp/",
            json=_rpc(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            ),
            headers=headers,
        ).json()["result"]["serverInfo"]
        tools = client.post("/api/mcp/", json=_rpc("tools/list"), headers=headers).json()["result"][
            "tools"
        ]
        projects = client.post(
            "/api/mcp/",
            json=_rpc("tools/call", {"name": "list_projects", "arguments": {}}),
            headers=headers,
        ).json()["result"]["structuredContent"]
        interface = client.post(
            "/api/mcp/",
            json=_rpc("resources/read", {"uri": "overmind://interface/current"}),
            headers=headers,
        ).json()["result"]
    identity = json.loads(interface["contents"][0]["text"])
    assert identity["connection"]["mcp_url"] == f"{expected_scheme}://testserver/api/mcp/"
    assert identity["tool_count"] == len(tools)
    assert identity["contract_version"] == server["version"]
    assert projects["connection"] == identity["connection"]
    assert projects["catalog_sha256"] == identity["catalog_sha256"]
    assert key not in json.dumps(identity)


def test_project_resource_exposes_scan_provenance():
    project, _ = _project()
    project.settings = {
        "repository_snapshot": {"repository": "acme/agent", "commit": "a" * 40},
        "last_synced_at": "2026-09-27T12:00:00Z",
    }
    project.save(update_fields=["settings"])
    context = MCPContext(
        user=User(email="snapshot@example.com"),
        token=APIToken(scope={"scope": "project", "permission": ["read"]}),
        project=project,
    )

    async def read():
        with bind_context(context):
            contents = list(await read_resource("overmind://project/current"))
        return json.loads(contents[0].content)

    resource = async_to_sync(read)()
    assert resource["repository_snapshot"] == project.settings["repository_snapshot"]
    assert resource["last_synced_at"] == project.settings["last_synced_at"]


def test_resource_templates_cover_the_public_resource_surface():
    templates = {
        template.uriTemplate.removesuffix("{?project_id}") for template in resource_templates()
    }
    assert templates == {
        "overmind://agent-artifacts/{id}",
        "overmind://agent-workspaces/{id}",
        "overmind://capabilities/{capability}",
        "overmind://context/snapshots/{id}",
        "overmind://traces/{trace_id}",
        "overmind://sessions/{session}",
        "overmind://datasets/{dataset}",
        "overmind://dataset-pipelines/{id}",
        "overmind://dataset-pipeline-packages/{id}",
        "overmind://dataset-pipeline-bindings/{id}",
        "overmind://pipeline-diagnostics/{id}",
        "overmind://checkpoints/{id}",
        "overmind://eval-rows/{row}",
        "overmind://eval-runs/{eval_run}",
        "overmind://eval-sets/{eval_set}",
        "overmind://finetunes/{job_id}",
        "overmind://deployments/{deployment}",
        "overmind://jobs/{kind}/{id}",
        "overmind://operations/{id}",
        "overmind://jobs/data_exploration/{id}/strata",
        "overmind://connectors/{connector}",
    }


def test_retained_trigger_receipt_uri_is_scoped_to_its_original_project():
    owner, other = mcp_context(["read"]), mcp_context(["read"])
    archive = ResearchExperiment.objects.create(
        project=owner.project,
        created_by=owner.user,
        name="Archive",
        objective="Inspect",
        version=1,
        fingerprint="c" * 64,
        request_key="archive",
    )
    uri = f"overmind://experiments/{archive.pk}/automation"

    async def read(context):
        with bind_context(context):
            contents = list(await read_resource(uri))
        return json.loads(contents[0].content)

    assert async_to_sync(read)(owner)["uri"] == uri
    with pytest.raises(McpError) as denied:
        async_to_sync(read)(other)
    assert denied.value.error.code == 404


def test_dataset_upload_resource_describes_cli_flow_and_server_limits():
    project, _ = _project()
    token = APIToken(scope={"scope": "project", "permission": ["read"]})
    context = MCPContext(
        user=User(email="upload-resource@example.com"), token=token, project=project
    )

    async def read():
        with bind_context(context):
            contents = list(await read_resource("overmind://dataset-upload"))
        return json.loads(contents[0].content)

    resource = async_to_sync(read)()
    assert resource["extensions"] == [
        ".csv",
        ".tsv",
        ".json",
        ".jsonl",
        ".ndjson",
        ".parquet",
        ".xlsx",
        ".pdf",
        ".docx",
        ".md",
        ".txt",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
    ]
    assert resource["max_bytes"] == 2 * 1024**3
    assert resource["json_array_max_bytes"] == 256 * 1024**2
    assert "capped at 2 GiB" in resource["limits"]
    assert "capped at 256 MiB" in resource["limits"]
    assert resource["command"] == "overmind dataset upload FILE --project-id PROJECT --json"
    assert "OVERMIND_API_KEY" in resource["auth"]
    assert "get_job" in resource["next_mcp_calls"][0]


def test_dataset_export_resource_describes_local_download_and_trace_flow():
    project, _ = _project()
    token = APIToken(scope={"scope": "project", "permission": ["read"]})
    context = MCPContext(
        user=User(email="export-resource@example.com"), token=token, project=project
    )

    async def read():
        with bind_context(context):
            contents = list(await read_resource("overmind://dataset-export"))
        return json.loads(contents[0].content)

    resource = async_to_sync(read)()
    assert resource["command"] == "overmind dataset export DATASET --json"
    assert resource["formats"] == ["jsonl", "csv"]
    assert "dataset id" in resource["dataset"]
    assert "--api-url" in resource["config"]
    assert "--path" in resource["config"]
    assert (
        "select traces -> land a dataset from traces -> run dataset export locally"
        in resource["flow"]
    )
    assert "no export_trace MCP tool" in resource["trace_export"]


def test_checkpoint_download_resource_describes_cli_boundary_and_availability():
    project, _ = _project()
    token = APIToken(scope={"scope": "project", "permission": ["read"]})
    context = MCPContext(
        user=User(email="checkpoint-resource@example.com"), token=token, project=project
    )

    async def read():
        with bind_context(context):
            contents = list(await read_resource("overmind://checkpoint-download"))
        return json.loads(contents[0].content)

    resource = async_to_sync(read)()
    assert resource["command"] == "overmind model download-checkpoint DEPLOYMENT --json"
    assert "deployment id supplied by MCP" in resource["deployment"]
    assert "OVERMIND_API_KEY" in resource["auth"]
    assert "--api-url" in resource["config"]
    assert "presigned S3" in resource["mcp_boundary"]
    assert "model context" in resource["mcp_boundary"]
    assert "archived checkpoints" in resource["availability"]
    assert "path" in resource["output"]
    assert "bytes_written" in resource["output"]
    assert "refuses to overwrite" in resource["overwrite"]


def test_connector_setup_resource_describes_human_cli_boundary():
    project, _ = _project()
    token = APIToken(scope={"scope": "project", "permission": ["read"]})
    context = MCPContext(
        user=User(email="connector-setup@example.com"), token=token, project=project
    )

    async def read():
        with bind_context(context):
            contents = list(await read_resource("overmind://connector-setup"))
        return json.loads(contents[0].content)

    resource = async_to_sync(read)()
    encoded = json.dumps(resource)
    assert resource["command"] == "overmind connector add langfuse --json"
    assert resource["types"][0]["env"] == ["LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"]
    assert "Do not have the agent export keys" in resource["boundary"]
    assert "inspect_connectors" in resource["next_mcp_calls"][0]
    assert "needs_secret" not in encoded
    assert "api_key" not in encoded


def test_static_resource_manifest_includes_checkpoint_download_guidance():
    resources = resource_list()

    uris = {str(resource.uri) for resource in resources}
    assert "overmind://checkpoint-download" in uris
    assert "overmind://connector-setup" in uris
    assert "overmind://activity" in uris


@pytest.mark.usefixtures("trace_collector")
def test_resource_reads_are_json_and_project_scoped():
    project, _ = _project()
    capability = Capability.objects.create(project=project, name="Support", slug="support")
    session = Conversation.objects.create(project=project, external_id="session-1", name="Session")
    Span.objects.create(
        span_id="0123456789abcdef",
        trace_id="a" * 32,
        project=project,
        capability=capability,
        conversation=session,
        name="request",
        start_time_ns=1,
        end_time_ns=2,
        duration_ns=1,
        status_code=1,
    )
    dataset = Dataset.objects.create(project=project, name="Eval")
    eval_run = EvalRun.objects.create(project=project, name="Run", dataset=dataset)
    finetune = FinetuningJob.objects.create(
        project=project,
        capability=capability,
        dataset=dataset,
        base_model="model/base",
    )
    deployment = DeployedModel.objects.create(project=project, model_id="ft-support")
    token = APIToken(scope={"scope": "project", "permission": ["read"]})
    context = MCPContext(user=User(email="resource@example.com"), token=token, project=project)

    uris = [
        "overmind://project/current",
        f"overmind://capabilities/{capability.id}",
        f"overmind://traces/{'a' * 32}",
        f"overmind://sessions/{session.id}",
        f"overmind://datasets/{dataset.id}",
        f"overmind://eval-runs/{eval_run.id}",
        f"overmind://finetunes/{finetune.id}",
        f"overmind://deployments/{deployment.id}",
        f"overmind://jobs/dataset_run/{dataset.id}",
    ]

    async def read_all():
        with bind_context(context):
            for uri in uris:
                contents = list(await read_resource(uri))
                assert contents[0].mime_type == "application/json"
                assert '"uri":' in contents[0].content

    seed_trace_rows(project)
    async_to_sync(read_all)()


@pytest.mark.parametrize(("span_count", "truncated"), [(100, False), (101, True)])
@pytest.mark.usefixtures("trace_collector")
def test_trace_resource_uses_the_verifier_span_limit(span_count, truncated):
    project, _ = _project()
    trace_id = f"{span_count:032d}"
    root_id = f"{span_count:03d}{0:013d}"
    Span.objects.bulk_create(
        [
            Span(
                span_id=f"{span_count:03d}{index:013d}",
                trace_id=trace_id,
                parent_span_id=None if index == 0 else root_id,
                project=project,
                name="run" if index == 0 else "step",
                start_time_ns=index,
                end_time_ns=index + 1,
                duration_ns=1,
            )
            for index in range(span_count)
        ]
    )

    seed_trace_rows(project)
    resource = _read(project, f"overmind://traces/{trace_id}")

    assert resource["span_count"] == span_count
    assert resource["truncated"] is truncated
    assert len(resource["spans"]) == min(span_count, 100)


@pytest.mark.usefixtures("trace_collector")
def test_trace_resource_preserves_resource_attrs_for_verification():
    project, _ = _project()
    trace_id = "3" * 32
    resource_attrs = {"overmind.capability.id": str(uuid.uuid4())}
    Span.objects.create(
        span_id="0123456789abcdef",
        trace_id=trace_id,
        project=project,
        name="run",
        start_time_ns=1,
        end_time_ns=2,
        duration_ns=1,
        resource_attrs=resource_attrs,
    )

    seed_trace_rows(project)
    resource = _read(project, f"overmind://traces/{trace_id}")

    assert resource["spans"][0]["resource_attrs"].items() >= resource_attrs.items()


def test_safe_json_redacts_nested_secret_key_styles():
    secret_values = {
        "api-secret",
        "refresh-secret",
        "private-secret",
    }
    redacted = safe_json(
        {
            "apiKey": "api-secret",
            "REFRESH.TOKEN": "refresh-secret",
            "nested": [{"private-key": "private-secret", "label": "kept"}],
        }
    )

    encoded = json.dumps(redacted)
    for secret in secret_values:
        assert secret not in encoded
    assert redacted == {"nested": [{"label": "kept"}]}


def test_token_measurements_remain_visible_without_exposing_credentials():
    measurements = {
        "trained_tokens": 54000,
        "max_tokens": 8192,
        "max_new_tokens": 128,
        "padded_tokens": 32768,
        "tokens": 54000,
        "supervised_tokens": 1200,
    }
    assert safe_json({"forecast": measurements}) == {"forecast": measurements}
    for value in ("credential-value", {"value": 12}, [12], True, float("nan")):
        assert safe_json({**dict.fromkeys(measurements, value), "access_token": 1234}) == {}


def test_finetune_resource_redacts_all_checkpoint_url_styles():
    project, _ = _project()
    signed_url = "https://storage.example/checkpoint?X-Amz-Signature=signed-value"
    dataset = Dataset.objects.create(project=project, name="Training")
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        base_model="model/base",
        cost_usd="0.2500",
        group_id=uuid.uuid4(),
        hyperparameters={"objective": "decision_cross_entropy"},
        requested_configuration={
            "configuration": {
                "hyperparameters": {
                    "monitoring": {"generation": {"max_new_tokens": 128}},
                    "provider_token": "provider-secret",
                }
            }
        },
        result={"inference_contract": "typed_probabilities"},
        progress={
            "diagnostics": {"stage": "initial_validation", "completed": 600, "total": 1200},
            "checkpoint_uri": signed_url,
            "checkpointUri": signed_url,
            "CHECKPOINT.URI": signed_url,
            "download_url": signed_url,
            "downloadUrl": signed_url,
            "DOWNLOAD-URL": signed_url,
            "nested": {
                "apiKey": "api-secret",
                "refreshToken": "refresh-secret",
                "safe": "kept",
            },
        },
    )
    token = APIToken(scope={"scope": "project", "permission": ["read"]})
    context = MCPContext(user=User(email="resource@example.com"), token=token, project=project)

    async def read():
        with bind_context(context):
            contents = list(await read_resource(f"overmind://finetunes/{job.id}"))
        return json.loads(contents[0].content)

    resource = async_to_sync(read)()
    assert resource["cost_usd"] == 0.25
    assert resource["group_id"] == str(job.group_id)
    assert resource["training_objective"] == "decision_cross_entropy"
    assert resource["inference_contract"] == "typed_probabilities"
    encoded = json.dumps(resource)
    assert signed_url not in encoded
    assert "api-secret" not in encoded
    assert "refresh-secret" not in encoded
    assert "provider-secret" not in encoded
    frozen = resource["record"]["requested"]["configuration"]["hyperparameters"]
    assert frozen["monitoring"]["generation"]["max_new_tokens"] == 128
    assert resource["progress"] == {
        "diagnostics": {"stage": "initial_validation", "completed": 600, "total": 1200},
        "nested": {"safe": "kept"},
        "stage_label": "Pre-training baseline evaluation",
        "stage_description": (
            "Measuring the starting model on the development set before training begins."
        ),
    }
    result = call_tool("get_job", {"kind": "finetune", "id": str(job.id)}, context)
    assert result.isError is False, result.structuredContent
    assert result.structuredContent["progress"] == resource["progress"]


@asgi_db
@pytest.mark.usefixtures("trace_collector")
def test_resource_read_through_transport_returns_safe_not_found_error():
    project, raw_key = _project()
    del project
    with TestClient(create_mcp_application()) as client:
        response = client.post(
            "/api/mcp/",
            json=_rpc("resources/read", {"uri": "overmind://traces/missing"}),
            headers={"X-Api-Key": raw_key, "Accept": "application/json"},
        )

    assert response.status_code == 200
    error = response.json()["error"]
    assert error["code"] == 404
    assert "missing" in error["message"]
    assert "Traceback" not in response.text


def _read(project, uri: str) -> dict:
    token = APIToken(scope={"scope": "project", "permission": ["read"]})
    context = MCPContext(user=User(email="resource@example.com"), token=token, project=project)

    async def read():
        with bind_context(context):
            contents = list(await read_resource(uri))
        return json.loads(contents[0].content)

    return async_to_sync(read)()


def _tool_context(project) -> MCPContext:
    token = APIToken(scope={"scope": "project", "permission": ["read"]})
    return MCPContext(user=User(email="job@example.com"), token=token, project=project)


def test_dataset_resource_matches_inspect_fields_and_hides_paths(settings):
    from conftest import EVAL_ROWS

    from overbae.services.datasets import land

    project, _ = _project()
    capability = Capability.objects.create(project=project, name="Support", slug="support")
    dataset = Dataset.objects.create(
        project=project,
        name="Eval set",
        capability=capability,
        state=Dataset.State.LANDING,
    )
    land.land_rows(dataset, list(EVAL_ROWS))
    dataset.refresh_from_db()
    from overbae.services.mcp.contracts.datasets import serialize_dataset_detail

    payload = _read(project, f"overmind://datasets/{dataset.id}")
    encoded = json.dumps(payload)
    local = serialize_dataset_detail(dataset).model_dump(mode="json", by_alias=True)

    assert payload["id"] == str(dataset.id)
    assert payload["name"] == dataset.name
    assert "intent" not in payload
    assert payload["source_kind"] == Dataset.SourceKind.FILE
    assert payload["state"] == Dataset.State.IDLE
    assert payload["capability"]["id"] == str(capability.id)
    assert payload["active"]["rows"] == 2
    assert payload["active"]["id"]
    assert payload["active"]["version"]
    assert payload["cells"]
    assert payload["cells_truncated"] is False
    assert payload["sample"]["cell_id"] == payload["active"]["id"]
    assert len(payload["sample"]["rows"]) == 2
    assert "recent_chat" not in payload
    assert payload["next_actions"]
    assert payload["human_action"]["command"] == "overmind dataset export DATASET --json"
    assert "api_key" not in json.dumps(payload["human_action"]).lower()
    assert "OVERMIND_API_KEY" not in encoded
    assert str(settings.MEDIA_ROOT) not in encoded
    assert ".parquet" not in encoded
    assert "upload/" not in encoded
    assert local["id"] == payload["id"]
    assert local["cells"]
    assert local["human_action"]["command"] == payload["human_action"]["command"]


def test_get_job_dataset_run_tracks_state_and_emits_job_resource_link():
    project, _ = _project()
    dataset = Dataset.objects.create(
        project=project,
        name="Notebook",
        state=Dataset.State.LANDING,
    )
    Cell.objects.create(dataset=dataset, position=0, title="Source", state=Cell.State.QUEUED)
    from overbae.models import DatasetLandingWork

    admission = DatasetLandingWork.objects.create(
        project=project, dataset=dataset, owner=uuid.uuid4()
    )
    dataset.operation = {"task_id": str(admission.pk)}
    dataset.save(update_fields=["operation"])
    context = _tool_context(project)
    uri = f"overmind://jobs/dataset_run/{dataset.id}"

    states = (
        Dataset.State.LANDING,
        Dataset.State.RUNNING,
        Dataset.State.IDLE,
        Dataset.State.ERROR,
    )
    for state in states:
        Dataset.objects.filter(pk=dataset.pk).update(
            state=state, error="clipped-secret" if state == Dataset.State.ERROR else ""
        )
        result = call_tool("get_job", {"kind": "dataset_run", "id": str(dataset.id)}, context)
        assert result.isError is False, result.structuredContent
        body = result.structuredContent
        assert body["kind"] == "dataset_run"
        assert body["id"] == str(dataset.id)
        assert body["status"] == state
        assert body["progress"]["admission"]["id"] == str(admission.pk)
        assert body["progress"]["admission"]["state"] == "waiting"
        assert body["progress"]["admission"]["per_project_limit"] == 1
        assert str(admission.owner) not in json.dumps(body)
        assert body["resource"]["uri"] == uri
        assert body["details"]["next_action"]["tool"]
        links = [str(item.uri) for item in result.content if isinstance(item, types.ResourceLink)]
        assert uri in links
        assert f"overmind://datasets/{dataset.id}" in links
        job = _read(project, uri)
        assert job["status"] == state
        assert job["dataset"]["uri"] == f"overmind://datasets/{dataset.id}"
        assert "latest_turn" not in job

    assert result.structuredContent["job_error"] == "clipped-secret"
    assert result.structuredContent["details"]["next_action"]["tool"] in {
        "inspect_dataset",
        "inspect_dataset_workbench",
    }


def test_dataset_run_job_is_project_scoped():
    project, _ = _project()
    other = Project.objects.create(name="Other", slug=f"other-{uuid.uuid4().hex[:8]}")
    foreign = Dataset.objects.create(project=other, name="Foreign")
    context = _tool_context(project)

    missing = call_tool("get_job", {"kind": "dataset_run", "id": str(foreign.id)}, context)
    retired = call_tool("get_job", {"kind": "dataset_build", "id": str(foreign.id)}, context)

    assert missing.isError is True
    assert missing.structuredContent["error"]["code"] == "resource_not_found"
    assert retired.isError is True
    assert retired.structuredContent["error"]["code"] == "invalid_input"

    from mcp.shared.exceptions import McpError

    with pytest.raises(McpError):
        _read(project, f"overmind://datasets/{foreign.id}")
    with pytest.raises(McpError):
        _read(project, f"overmind://jobs/dataset_run/{foreign.id}")


def test_native_running_resource_retains_latest_metrics_and_contract():
    from conftest import TRAIN_ROWS, frozen_dataset

    project, _ = _project()
    dataset = frozen_dataset(project, TRAIN_ROWS, contract="train")
    points = [{"step": n, "train_loss": 1 / n, "api_key": "must-redact"} for n in range(1, 251)]
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        base_model="Qwen/Qwen3.5-4B",
        status="running",
        hyperparameters={"objective": "decision_cross_entropy"},
        progress={"trained_steps": 250, "metrics": {"loss": points}, "metrics_history": points},
    )
    context = MCPContext(
        user=User(email="reader@example.com"),
        token=APIToken(scope={"scope": "project", "permission": ["read"]}),
        project=project,
    )

    async def read():
        with bind_context(context):
            contents = list(await read_resource(f"overmind://finetunes/{job.id}"))
        return json.loads(contents[0].content)

    resource = async_to_sync(read)()
    assert resource["inference_contract"] == "decision"
    assert resource["loss"][-1]["step"] == 250
    assert resource["progress"]["metrics_history"][-1]["step"] == 250
    assert "must-redact" not in json.dumps(resource)


def test_capability_resource_exposes_tool_branches_and_execution_steps():
    project, _ = _project()
    branch = {
        "condition": "Select element",
        "basis": "code",
        "action": "Read options",
        "outcome": "Choices",
        "next": "Decide again",
        "provenance": ["tools.py#L20-L35"],
    }
    capability = Capability.objects.create(
        project=project,
        name="Browser",
        slug="browser",
        improvement_metadata={
            "capability_card": {
                "tool_spec": [
                    {"name": "click", "purpose": "Activate", "args": "index", "branches": [branch]}
                ]
            }
        },
    )
    context = MCPContext(
        user=User(email="reader@example.com"),
        token=APIToken(scope={"scope": "project", "permission": ["read"]}),
        project=project,
    )

    async def read():
        with bind_context(context):
            contents = list(await read_resource(f"overmind://capabilities/{capability.id}"))
        return json.loads(contents[0].content)

    result = async_to_sync(read)()
    assert result["tool_spec"][0]["branches"] == [branch]
    assert result["trajectory_map"] == []


@asgi_db
def test_eval_set_pages_preserve_complete_sources_and_project_scope():
    project, key = _project()
    _, other_key = _project()
    eval_set = EvalSet.objects.create(project=project, name="Audit")
    sources = ["def evaluate(span):\n    return True\n# " + str(i) * 2500 for i in range(3)]
    for i, source in enumerate(sources):
        eval_set.rows.add(
            EvalMatrix.objects.create(
                project=project, name=f"row-{i}", type="deterministic", source=source
            )
        )
    uri = f"overmind://eval-sets/{eval_set.id}"
    with TestClient(create_mcp_application()) as client:

        def read(suffix, api_key=key):
            return client.post(
                "/api/mcp/",
                json=_rpc("resources/read", {"uri": uri + suffix}),
                headers={"X-Api-Key": api_key, "Accept": "application/json"},
            ).json()

        first = json.loads(read("?limit=2")["result"]["contents"][0]["text"])
        last = json.loads(read("?limit=2&offset=2")["result"]["contents"][0]["text"])
        assert [r["source"] for r in first["rows"] + last["rows"]] == sources
        assert first["total"] == 3 and first["next_offset"] == 2
        assert last["next_offset"] is None and not last["rows_truncated"]
        assert "error" in read("?offset=-1")
        assert "error" in read("?limit=101")
        assert "error" in read("", other_key)
