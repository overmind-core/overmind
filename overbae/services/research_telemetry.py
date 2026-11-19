import logging
from contextlib import contextmanager
from functools import lru_cache
from time import perf_counter

from celery.signals import worker_process_shutdown, worker_shutdown
from django.conf import settings
from django.db import transaction
from opentelemetry import trace
from opentelemetry.context import Context, attach, detach
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from overbae.models import ResearchAction, ResearchAssignment
from overmind import attrs, tracing

logger = logging.getLogger(__name__)
PROPAGATOR = TraceContextTextMapPropagator()


def flush(**kwargs):
    try:
        tracing.flush_traces(timeout_millis=1000)
    except Exception:
        logger.warning("Research telemetry shutdown flush failed")


# Prefork recycling exits without Python's atexit exporter shutdown.
worker_process_shutdown.connect(flush, weak=False)
worker_shutdown.connect(flush, weak=False)


def configure():
    key = settings.RESEARCH_TELEMETRY_API_KEY
    endpoint = settings.RESEARCH_TELEMETRY_API_URL
    project = settings.RESEARCH_TELEMETRY_PROJECT_ID
    if not all((key, endpoint, project)):
        return False
    return configure_exporter(key, endpoint, project)


@lru_cache(maxsize=1)
def configure_exporter(key, endpoint, project):
    # Never inherit the SDK's cloud destination or a developer's saved credentials.
    return tracing.init(
        overmind_api_key=key,
        overmind_base_url=endpoint,
        project_id=project,
        service_name="overmind-research",
        providers=None,
        export_orphan_spans=True,
    )


def identity(assignment, agent=None):
    attributes = {
        "research.assignment.id": str(assignment.pk),
        "research.project.id": str(assignment.project_id),
        "research.specification.fingerprint": assignment.fingerprint,
    }
    if assignment.experiment_revision_id:
        attributes["research.revision.id"] = str(assignment.experiment_revision_id)
    if controller := assignment.specification.get("task", {}).get("controller_assignment"):
        attributes["research.controller.id"] = str(controller)
    if agent is not None:
        attributes.update({"research.agent.id": str(agent.pk), "research.agent.role": agent.role})
    return attributes


@transaction.atomic
def parent(assignment):
    saved = ResearchAssignment.objects.select_for_update().get(pk=assignment.pk)
    if not saved.trace_context:
        controller = saved.specification.get("task", {}).get("controller_assignment")
        inherited = (
            ResearchAssignment.objects.filter(pk=controller, project_id=saved.project_id)
            .values_list("trace_context", flat=True)
            .first()
            if controller
            else None
        )
        token = attach(PROPAGATOR.extract(inherited) if inherited else Context())
        try:
            with tracing.start_span("research.assignment", attributes=identity(saved)) as span:
                if span.is_recording():
                    PROPAGATOR.inject(saved.trace_context)
                    saved.save(update_fields=["trace_context"])
        finally:
            detach(token)
    return saved.trace_context


@contextmanager
def span(name, assignment, *, agent=None, attributes=None, started_at=None, completed_at=None):
    manager = None
    token = None
    current = trace.INVALID_SPAN
    try:
        if configure():
            root = PROPAGATOR.extract(parent(assignment))
            current_context = trace.get_current_span().get_span_context()
            if current_context.trace_id != trace.get_current_span(root).get_span_context().trace_id:
                token = attach(root)
            values = {**identity(assignment, agent), **(attributes or {})}
            if started_at is not None:
                current = tracing.get_tracer().start_span(
                    name, attributes=values, start_time=int(started_at.timestamp() * 1e9)
                )
                manager = trace.use_span(
                    current, record_exception=False, set_status_on_exception=False
                )
            else:
                manager = tracing.start_span(name, attributes=values)
            current = manager.__enter__()
    except Exception:
        # Telemetry must neither interrupt work nor expose credentials in an exception log.
        logger.warning("Research telemetry unavailable")
        manager = None
    try:
        yield current
    except BaseException as exc:
        try:
            current.set_status(trace.Status(trace.StatusCode.ERROR, type(exc).__name__))
        except Exception:
            logger.warning("Research telemetry status failed")
        raise
    finally:
        try:
            if manager is not None:
                # Arbitrary tool/provider exception text can contain source data or secrets.
                manager.__exit__(None, None, None)
                if started_at is not None:
                    current.end(
                        end_time=int(completed_at.timestamp() * 1e9) if completed_at else None
                    )
        except Exception:
            logger.warning("Research telemetry finalization failed")
        finally:
            if token is not None:
                try:
                    detach(token)
                except Exception:
                    logger.warning("Research telemetry context cleanup failed")


def action_completed(action):
    started = perf_counter()
    try:
        if configure():
            emit_action(action.pk, started)
    except Exception:
        logger.warning("Research action telemetry unavailable")


def event_recorded(event):
    started = perf_counter()
    try:
        attributes = {"research.event.id": event.pk, "research.event.kind": event.kind}
        for key in ("node", "scope", "state", "attempt", "run", "revision", "action"):
            value = event.payload.get(key)
            if isinstance(value, (str, int)):
                attributes[f"research.event.{key}"] = value
        with span(
            "research.event", event.assignment, agent=event.agent, attributes=attributes
        ) as emitted:
            emitted.set_attribute("research.telemetry.setup_ms", (perf_counter() - started) * 1000)
    except Exception:
        logger.warning("Research event telemetry unavailable")


@transaction.atomic
def emit_action(identifier, started):
    # Serialize duplicate deliveries independently of the caller's stale model instance.
    action = (
        ResearchAction.objects.select_for_update(of=("self",))
        .select_related("agent__assignment")
        .get(pk=identifier)
    )
    if action.trace_context:
        return
    attributes = {
        "research.action.id": str(action.pk),
        "research.action.tool": action.tool,
        "research.action.fingerprint": action.fingerprint,
        "research.action.state": action.state,
    }
    for key in ("context_estimated_tokens", "tool_schema_estimated_tokens"):
        if isinstance(action.arguments.get(key), int):
            attributes[f"research.{key}"] = action.arguments[key]
    operation = action.arguments.get("operation") or action.arguments.get("name")
    if operation:
        attributes["research.action.operation"] = operation
    if action.experiment_node:
        attributes["research.node.id"] = action.experiment_node
    if action.experiment_revision_id:
        attributes["research.revision.id"] = str(action.experiment_revision_id)
    result = action.result if isinstance(action.result, dict) else {}
    if action.tool in {"model", "review_model"}:
        requested = action.arguments.get("model") or result.get("model")
        if requested:
            attributes[attrs.LLM_MODEL] = str(requested)
        for source, target in (
            ("served_model", attrs.LLM_RESPONSE_MODEL),
            ("provider", attrs.LLM_PROVIDER),
            ("prompt_tokens", attrs.LLM_PROMPT_TOKENS),
            ("completion_tokens", attrs.LLM_COMPLETION_TOKENS),
            ("cached_tokens", attrs.LLM_CACHE_READ_TOKENS),
        ):
            if action.usage.get(source) is not None:
                attributes[target] = action.usage[source]
        if action.cost_usd is not None:
            attributes[attrs.LLM_COST] = float(action.cost_usd)
    else:
        attributes[attrs.TOOL_NAME] = action.tool
    outputs = result.get("outputs")
    for port, binding in (outputs if isinstance(outputs, dict) else {}).items():
        if isinstance(binding, dict):
            for key in ("artifact", "fingerprint", "cell", "job", "evaluation", "deployment"):
                if binding.get(key):
                    attributes[f"research.output.{port}.{key}"] = str(binding[key])
    if action.started_at and action.completed_at:
        attributes["research.action.duration_ms"] = (
            action.completed_at - action.started_at
        ).total_seconds() * 1000
    for key in ("prompt_tokens", "completion_tokens", "cached_tokens", "response_ms"):
        value = action.usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            attributes[f"research.usage.{key}"] = value
    for key in ("provider", "served_model", "provider_id", "service_tier"):
        if value := action.usage.get(key):
            attributes[f"research.provider.{key}"] = str(value)
    if action.cost_usd is not None:
        attributes["research.cost.recorded_usd"] = float(action.cost_usd)
    estimate = action.usage.get("cost_estimate") or {}
    if isinstance(estimate, dict) and estimate.get("estimated_usd") is not None:
        attributes["research.cost.estimated_usd"] = float(estimate["estimated_usd"])
    attributes["research.cost.known"] = action.cost_usd is not None
    with span(
        "research.action",
        action.agent.assignment,
        agent=action.agent,
        attributes=attributes,
        started_at=action.started_at or action.created_at,
        completed_at=action.completed_at,
    ) as emitted:
        if action.state in {"failed", "unknown", "denied"}:
            emitted.set_status(trace.Status(trace.StatusCode.ERROR, action.state))
        if emitted.is_recording():
            context = {}
            PROPAGATOR.inject(context)
            ResearchAction.objects.filter(pk=action.pk).update(trace_context=context)
            action.trace_context = context
        emitted.set_attribute("research.telemetry.setup_ms", (perf_counter() - started) * 1000)
