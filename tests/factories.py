"""Shared row builders and stubs. Import what you need; tests keep their own
domain-specific wrappers on top of these."""

from __future__ import annotations

import uuid
from typing import Any

from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from overbae.models import (
    APIToken,
    Capability,
    ConnectorCredential,
    ConnectorSyncConfig,
    Dataset,
    EvalMatrix,
    EvalSet,
    ExperimentExecution,
    Project,
    ProjectMembership,
    ResearchExperiment,
    Span,
    TrainingCampaign,
    User,
)
from overbae.services.datasets import land


def make_user(email: str | None = None, **fields: Any) -> User:
    return User.objects.create_user(
        email=email or f"u-{uuid.uuid4().hex[:8]}@example.com",
        password="test-pass-123",
        clerk_user_id=f"clerk_{uuid.uuid4().hex}",
        **fields,
    )


def auth_client(user: User) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    return client


def api_key_client(user: User, project: Project | None = None) -> APIClient:
    raw_key, _ = APIToken.create_for_user(user, project=project)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=raw_key)
    return client


def make_project(name: str = "P", *, member: User | None = None, **fields: Any) -> Project:
    fields.setdefault("slug", f"p-{uuid.uuid4().hex[:8]}")
    # Its first member created it, and owns it.
    fields.setdefault("owner", member)
    project = Project.objects.create(name=name, **fields)
    if member is not None:
        make_member(member, project)
    return project


def archive_assignment(assignment):
    archived = ResearchExperiment.objects.create(
        project=assignment.project,
        created_by=assignment.created_by,
        name="Saved research",
        objective="Review the source",
        request_key="archive",
        fingerprint="a" * 64,
        version=1,
    )
    document = {
        "nodes": [
            {
                "id": "inspect",
                "kind": "research",
                "title": "Inspect",
                "position": {"x": 0, "y": 0},
                "config": {},
            }
        ],
        "edges": [],
    }
    revision = archived.revisions.create(
        number=1,
        request_key="revision",
        document=document,
        fingerprint="b" * 64,
    )
    assignment.experiment_revision = revision
    assignment.save(update_fields=["experiment_revision"])
    return ExperimentExecution.objects.create(
        assignment=assignment,
        revision=revision,
        document=document,
        fingerprint=revision.fingerprint,
    )


def make_member(user: User, project: Project) -> ProjectMembership:
    return ProjectMembership.objects.create(user=user, project=project)


def member_client(project: Project) -> APIClient:
    user = make_user()
    make_member(user, project)
    return auth_client(user)


def make_connector(
    connector_type: str,
    *,
    source_project_id: str = "",
    base_url: str = "",
    api_key: str = "key",
    api_secret: str = "",
    project: Project | None = None,
    capability_mapping: dict | None = None,
    name: str = "",
    **config: Any,
) -> ConnectorCredential:
    credential = ConnectorCredential.objects.create(
        project=project or make_project(),
        name=name or f"{connector_type}-{uuid.uuid4().hex[:6]}",
        connector_type=connector_type,
        base_url=base_url,
        api_key=api_key,
        api_secret=api_secret,
        api_version="v2" if connector_type == "langfuse" else "unknown",
        capability_mapping=capability_mapping or {},
    )
    ConnectorSyncConfig.objects.create(
        credential=credential,
        version=1,
        source_project_id=source_project_id,
        lookback_days=config.pop("lookback_days", 3),
        effective_from=timezone.now(),
        **config,
    )
    return credential


def sync_until_live(credential: ConnectorCredential, *, chunks: int = 50) -> ConnectorCredential:
    from overbae.tasks.connector_sync import sync_connector_chunk

    for _ in range(chunks):
        ConnectorCredential.objects.filter(id=credential.id).update(next_poll_at=None)
        sync_connector_chunk(str(credential.id))
        credential.refresh_from_db()
        if credential.sync_status == ConnectorCredential.SyncStatus.LIVE:
            return credential
    raise AssertionError("backfill never reached LIVE")


def prepare_training(job, fake_modal):
    from overbae.services import training_preparation, training_release

    if not job.requested_configuration.get("runtime"):
        job.requested_configuration = {
            **job.requested_configuration,
            "runtime": training_release.current(),
        }
        job.save(update_fields=["requested_configuration"])
    preparation = training_preparation.for_job(job)
    training_preparation.advance(preparation.id)
    fake_modal.release("prepare_")
    training_preparation.advance(preparation.id)
    preparation.refresh_from_db()
    assert preparation.state == "ready", preparation.error
    return preparation


def reconcile_training(active_tasks: list[dict] | None = None) -> list[tuple[str, dict]]:
    from unittest.mock import MagicMock, patch

    from overbae.celery import get_celery_app
    from overbae.tasks.finetuning_reconciler import reconcile_finetuning_jobs

    sent: list[tuple[str, dict]] = []
    broker = MagicMock()
    broker.active.return_value = {"w1": active_tasks or []}
    broker.reserved.return_value = {}
    broker.scheduled.return_value = {}

    def _send(name, kwargs=None, **options):
        sent.append((name, kwargs or {}))
        return MagicMock(id=str(uuid.uuid4()))

    app = get_celery_app()
    # Celery's dispatch and broker inspection, not our code: capture sends, fake the workers.
    with (
        patch.object(app, "send_task", side_effect=_send),
        patch.object(app.control, "inspect", return_value=broker),
        patch("overbae.tasks.model_deployment.register_finetuned_model.delay"),
    ):
        reconcile_finetuning_jobs()
    return sent


def ingest_spans(project: Project, spans: list[dict[str, Any]], resource: dict | None = None):
    """POST spans to the OTLP endpoint as a real exporter would. Each span is
    ``{"name", "attributes", "trace_id"?, "span_id"?, "parent"?}``; ids are hex."""
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )
    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
    from opentelemetry.proto.resource.v1.resource_pb2 import Resource
    from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans
    from opentelemetry.proto.trace.v1.trace_pb2 import Span as ProtoSpan

    def value(v):
        if isinstance(v, bool):
            return AnyValue(bool_value=v)
        if isinstance(v, int):
            return AnyValue(int_value=v)
        if isinstance(v, float):
            return AnyValue(double_value=v)
        return AnyValue(string_value=str(v))

    def attributes(mapping):
        return [KeyValue(key=k, value=value(v)) for k, v in (mapping or {}).items()]

    default_trace = uuid.uuid4().hex
    proto = [
        ProtoSpan(
            trace_id=bytes.fromhex(span.get("trace_id") or default_trace),
            span_id=bytes.fromhex(span.get("span_id") or uuid.uuid4().hex[:16]),
            parent_span_id=bytes.fromhex(span["parent"]) if span.get("parent") else b"",
            name=span["name"],
            start_time_unix_nano=1_000,
            end_time_unix_nano=9_000,
            attributes=attributes(span.get("attributes")),
        )
        for span in spans
    ]
    request = ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(
                resource=Resource(attributes=attributes(resource)),
                scope_spans=[ScopeSpans(spans=proto)],
            )
        ]
    )
    owner = make_user()
    make_member(owner, project)
    response = api_key_client(owner, project).post(
        "/api/v1/traces",
        data=request.SerializeToString(),
        content_type="application/x-protobuf",
    )
    assert response.status_code == 200, response.content
    return response


def make_capability(
    project: Project, name: str = "A", *, with_set: bool = False, **fields: Any
) -> Capability:
    """``with_set`` gives it an active eval set holding one llm row."""
    fields.setdefault("slug", f"{name.lower().replace(' ', '-')}-{uuid.uuid4().hex[:6]}")
    capability = Capability.objects.create(project=project, name=name, **fields)
    if with_set:
        eval_set = EvalSet.objects.create(project=project, capability=capability, name="Default")
        eval_set.rows.add(make_matrix_row(project, capability=capability))
        capability.active_eval_set = eval_set
        capability.save(update_fields=["active_eval_set"])
    return capability


def make_span(
    project: Project,
    *,
    trace_id: str,
    capability: Capability | None = None,
    parent_span_id: str | None = None,
    span_type: str = "",
    status_code: int = 1,
    start_ns: int = 0,
    attributes: dict[str, Any] | None = None,
    **fields: Any,
) -> Span:
    return Span.objects.create(
        span_id=uuid.uuid4().hex[:16],
        trace_id=trace_id,
        parent_span_id=parent_span_id,
        project=project,
        capability=capability,
        span_type=span_type,
        status_code=status_code,
        start_time_ns=start_ns,
        attributes=attributes or {},
        **fields,
    )


def make_matrix_row(
    project: Project,
    name: str = "Answers the question",
    *,
    capability: Capability | None = None,
    type: str = EvalMatrix.Type.LLM,
    source: str = "The output answers the question.",
    **fields: Any,
) -> EvalMatrix:
    return EvalMatrix.objects.create(
        project=project, capability=capability, name=name, type=type, source=source, **fields
    )


def make_research_campaign(assignment, key: str = "campaign", **fields: Any) -> TrainingCampaign:
    """A running training campaign that a research run started, found by its request key."""
    return TrainingCampaign.objects.create(
        project=assignment.project,
        created_by=assignment.created_by,
        request_key=f"research:{assignment.pk}:{key}",
        fingerprint=uuid.uuid5(assignment.pk, key).hex * 2,
        arguments=fields.pop("arguments", {}),
        max_trials=fields.pop("max_trials", 1),
        **fields,
    )


def decision_row(role: str, index: int) -> dict[str, Any]:
    """A row a decision trainer and a decision evaluator can both read."""
    request = {
        "state": f"{role} {index}",
        "question": "Choose",
        "kind": "choice",
        "options": ["yes", "no"],
    }
    return {
        "input": {"decision": request},
        "expected_output": {"probabilities": [1, 0]},
        "decision": {
            **request,
            "target_probabilities": [1, 0],
            "target_semantics": "categorical_gold",
            "target_provenance": {"source": "fixture"},
        },
    }


def decision_campaign(settings, tmp_path, *, with_final: bool = False):
    """A project with decision train and development versions, and a training campaign a
    person started over them. Returns the campaign and the cells by role."""
    settings.MEDIA_ROOT = tmp_path
    user = make_user()
    project = make_project("Campaign", member=user)
    cells = {}
    for role in ("train", "development", "final") if with_final else ("train", "development"):
        dataset = Dataset.objects.create(
            project=project,
            name=role,
        )
        land.land_rows(dataset, [decision_row(role, i) for i in range(4)], user=user)
        dataset.refresh_from_db()
        cells[role] = dataset.active_cell
    campaign = TrainingCampaign.objects.create(
        project=project,
        created_by=user,
        request_key="person",
        fingerprint="c" * 64,
        arguments={
            "name": "Classify decisions",
            "dataset": str(cells["train"].dataset_id),
            "cell": str(cells["train"].pk),
            "validation_cell": str(cells["development"].pk),
            "base_model": "Cloudflare/clef-flash",
        },
        max_trials=3,
    )
    values = {f"{role}_cell": str(cell.pk) for role, cell in cells.items()}
    return campaign, values
