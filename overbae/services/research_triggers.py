import json
import logging
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import CharField, Exists, F, Max, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Cast
from django.utils import timezone
from pydantic import ValidationError

from overbae.api.credit_gate import PaymentRequired
from overbae.core.errors import InputValidationError
from overbae.jobs import enqueue, failure_level, recovered, until
from overbae.models import (
    BillingTelemetry,
    Capability,
    Cell,
    Dataset,
    DatasetPipelineRun,
    ExperimentAsset,
    ProjectMembership,
    ResearchAction,
    ResearchArtifact,
    ResearchAssignment,
    ResearchEvent,
    ResearchExperiment,
    ResearchExperimentTrigger,
    ResearchTriggerEvent,
    ResearchTriggerFire,
    ResearchTriggerMutation,
    TrainingCampaign,
    WorkshopAction,
    WorkshopTask,
)
from overbae.services import (
    billing_ledger,
    context_graph,
    execution_mandates,
    experiment_engine,
    experiment_plans,
    integration_triggers,
    research,
    research_effects,
    research_experiments,
    research_metrics,
    research_questions,
    research_trigger_scans,
    research_wakes,
)
from overbae.services.research_trigger_contract import (
    ExternalEvent,
    TriggerMutation,
)

MAX_TRIGGERS = 5
RECHECK = timedelta(minutes=5)
PAGE = 200
logger = logging.getLogger(__name__)


class TriggerError(InputValidationError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code


def canonical(value):
    return json.loads(context_graph.canonical(value))


def authorize(experiment, user):
    if (
        experiment.deleted_at
        or not ProjectMembership.objects.filter(
            project_id=experiment.project_id,
            project__is_active=True,
            user_id=user.pk,
            user__is_active=True,
        ).exists()
    ):
        raise TriggerError("unauthorized_source", "Active project membership is required")


def snapshot(trigger):
    return canonical(
        {
            "id": str(trigger.pk),
            "experiment": str(trigger.experiment_id),
            "version": trigger.version,
            "kind": trigger.kind,
            "target": trigger.target,
            "instruction": trigger.instruction,
            "every_hours": trigger.every_hours,
            "capability": str(trigger.capability_id) if trigger.capability_id else None,
            "threshold": trigger.threshold,
            "max_sends": trigger.max_sends,
            "max_spend_credits": (
                None if trigger.max_spend_credits is None else str(trigger.max_spend_credits)
            ),
            "configuration": trigger.configuration,
            "enabled": trigger.enabled,
            "sends": trigger.sends,
            "next_at": trigger.next_at,
            "last_sent_at": trigger.last_sent_at,
            "disabled_at": trigger.disabled_at,
            "note": trigger.note,
            "created_at": trigger.created_at,
        }
    )


def validate_binding(project, binding, mandate=None):
    kind = binding["kind"]
    if kind == "value":
        return binding.get("value")
    identifier, pin = binding["id"], binding["fingerprint"]
    if kind == "cell":
        record = (
            Cell.objects.select_related("dataset")
            .filter(pk=identifier, dataset__project=project)
            .first()
        )
        if record is None or record.fingerprint != pin or record.state != "ok":
            raise TriggerError("input_unavailable", "The pinned cell is unavailable")
        if mandate:
            execution_mandates.require_cell(mandate, record, project=project)
        return {"kind": "data", "cell": str(record.pk), "fingerprint": pin}
    if kind == "artifact":
        record = ResearchArtifact.objects.filter(
            pk=identifier, assignment__project=project, sha256=pin
        ).first()
    elif kind == "asset":
        record = ExperimentAsset.objects.filter(
            pk=identifier, project=project, fingerprint=pin
        ).first()
    elif kind == "campaign":
        record = TrainingCampaign.objects.filter(
            pk=identifier, project=project, fingerprint=pin
        ).first()
    else:
        record = ResearchAssignment.objects.filter(
            pk=identifier, project=project, fingerprint=pin
        ).first()
    if record is None:
        raise TriggerError(
            "unauthorized_source", "The pinned reference is unavailable in this project"
        )
    if mandate and not any(
        item["kind"] == kind
        and item["id"] == str(identifier)
        and item["fingerprint"] in {None, pin}
        for item in mandate["sources"]
    ):
        raise TriggerError(
            "unauthorized_source", "The event reference is outside the admitted sources"
        )
    return binding


def validate_settings(experiment, settings):
    value = settings.model_dump(mode="json")
    config = value["configuration"]
    mandate = execution_mandates.normalize(config["mandate"])
    if mandate["experiment"] not in {None, str(experiment.pk)}:
        raise TriggerError("unauthorized_source", "The mandate belongs to another experiment")
    mandate["experiment"] = str(experiment.pk)
    for source in mandate["sources"]:
        if source["kind"] == "connector":
            try:
                expected = execution_mandates.connector_source(experiment.project, source["id"])
            except InputValidationError as exc:
                raise TriggerError(
                    "unauthorized_source", "The configured connector is unavailable"
                ) from exc
            available = source["fingerprint"] == expected["fingerprint"]
        elif source["kind"] == "dataset":
            available = Dataset.objects.filter(pk=source["id"], project=experiment.project).exists()
        elif source["kind"] == "capability":
            available = (
                Capability.objects.filter(pk=source["id"], project=experiment.project)
                .exclude(status="deleted")
                .exists()
            )
        else:
            binding = {
                "kind": source["kind"],
                "id": source["id"],
                "fingerprint": source["fingerprint"],
            }
            if not source["fingerprint"]:
                raise TriggerError(
                    "unauthorized_source", "Trigger resource grants require immutable fingerprints"
                )
            validate_binding(experiment.project, binding)
            available = True
        if not available:
            raise TriggerError(
                "unauthorized_source", "A source selector is unavailable in this project"
            )
    config["mandate"] = mandate
    if (
        settings.capability
        and not Capability.objects.filter(pk=settings.capability, project=experiment.project)
        .exclude(status="deleted")
        .exists()
    ):
        raise TriggerError("unauthorized_source", "The capability is unavailable in this project")
    if config["dataset"] and not any(
        item["kind"] == "dataset" and item["id"] == config["dataset"] for item in mandate["sources"]
    ):
        raise TriggerError(
            "unauthorized_source", "Dataset subscriptions require an admitted dataset selector"
        )
    if (
        settings.target == "wake"
        and not ResearchAssignment.objects.filter(
            Q(experiment_revision__experiment=experiment)
            | Q(execution_mandate__experiment=str(experiment.pk)),
            pk=config["assignment"],
            project=experiment.project,
        ).exists()
    ):
        raise TriggerError("unauthorized_source", "The wake target must belong to this experiment")
    if (
        config["revision"] != "current"
        and not experiment.revisions.filter(number=config["revision"]).exists()
    ):
        raise TriggerError("stale_plan", "The pinned experiment revision is unavailable")
    if settings.kind == "integration":
        document = experiment.revisions.get(number=config["revision"]).document
        for name in config["event_parameters"]:
            parameter = document.get("parameters", {}).get(name)
            if not parameter or parameter.get("type") != "string":
                raise TriggerError(
                    "validation_error", "The event model requires a string flow parameter"
                )
        missing = [
            name
            for name, parameter in document.get("parameters", {}).items()
            if parameter.get("required", True)
            and parameter.get("default") is None
            and name not in config["event_parameters"]
            and name not in config["parameters"]
        ]
        if missing:
            raise TriggerError(
                "validation_error", "Bind every required flow parameter before enabling the trigger"
            )
    return value


def replay(experiment, operation, raw, trigger_id):
    key = raw.get("request_key")
    previous = ResearchTriggerMutation.objects.filter(
        experiment=experiment, request_key=key
    ).first()
    if previous is None:
        return None
    if previous.input_schema == "trigger-create-settings":
        fields = {
            "kind",
            "instruction",
            "every_hours",
            "max_sends",
            "max_spend_credits",
            "capability",
            "threshold",
        }
        payload = {name: raw.get(name) for name in fields}
        extras = set(raw) - fields - {"request_key"}
        same = (
            operation == "create"
            and not extras
            and context_graph.fingerprint(payload) == previous.fingerprint
        )
    else:
        payload = {
            "operation": operation,
            "trigger": str(trigger_id) if trigger_id else None,
            "input": raw,
        }
        same = context_graph.fingerprint(payload) == previous.fingerprint
    if not same:
        raise TriggerError(
            "request_key_conflict", "This trigger request key has different settings"
        )
    return previous.response


@transaction.atomic
def configure(experiment, user, *, operation, payload, trigger_id=None):
    experiment = ResearchExperiment.objects.select_for_update().get(pk=experiment.pk)
    authorize(experiment, user)
    context_graph.require_storable(payload)
    previous = replay(experiment, operation, payload, trigger_id)
    if previous is not None:
        return previous
    try:
        request = TriggerMutation.model_validate(payload)
    except ValidationError as error:
        raise TriggerError("validation_error", str(error)) from error
    now = timezone.now()
    trigger = None
    if operation != "create":
        trigger = experiment.triggers.select_for_update().filter(pk=trigger_id).first()
        if trigger is None:
            raise TriggerError("unauthorized_source", "The trigger is unavailable")
        if request.expected_version != trigger.version:
            raise TriggerError("stale_trigger_version", "The trigger version changed")
    elif trigger_id or request.expected_version is not None:
        raise TriggerError("validation_error", "Create does not take a trigger or expected version")
    if operation in {"create", "update"}:
        if request.settings is None:
            raise TriggerError("validation_error", "Supply complete trigger settings")
        values = validate_settings(experiment, request.settings)
        source_state = {}
        if values["kind"] == "integration":
            previous = trigger.source_state if trigger and trigger.kind == "integration" else None
            if values["enabled"]:
                source_state = integration_triggers.initial_state(
                    request.settings.configuration.integration, previous
                )
            elif previous:
                source_state = previous
        if (
            values["enabled"]
            and experiment.triggers.filter(enabled=True)
            .exclude(pk=trigger.pk if trigger else None)
            .count()
            >= MAX_TRIGGERS
        ):
            raise TriggerError(
                "validation_error", f"An experiment has at most {MAX_TRIGGERS} active triggers"
            )
        values["capability_id"] = values.pop("capability")
        if trigger is None:
            trigger = ResearchExperimentTrigger(
                experiment=experiment, created_by=user, request_key=request.request_key
            )
        else:
            trigger.version += 1
        for key, value in values.items():
            setattr(trigger, key, value)
        if trigger.max_sends is not None and trigger.sends >= trigger.max_sends:
            trigger.enabled = False
        trigger.source_state = {**source_state, "effective_from": now.isoformat()}
        trigger.next_at = now + (
            timedelta(hours=trigger.every_hours) if trigger.kind == "schedule" else timedelta()
        )
        trigger.disabled_at = None if trigger.enabled else now
        trigger.note = "" if trigger.enabled else "disabled"
    elif operation == "disable":
        if request.settings is not None:
            raise TriggerError("validation_error", "Disable does not replace settings")
        trigger.enabled, trigger.disabled_at, trigger.note = False, now, "disabled"
        trigger.version += 1
    else:
        raise TriggerError("validation_error", "Choose create, update or disable")
    identity_input = {
        "operation": operation,
        "trigger": str(trigger_id) if trigger_id else None,
        "input": payload,
    }
    identity = context_graph.fingerprint(identity_input)
    if operation == "create":
        trigger.fingerprint = identity
    trigger.save()
    trigger.scans.filter(state="building").update(state="cancelled")
    trigger.fires.filter(state="pending").update(
        state="revoked" if operation == "disable" else "suppressed",
        reason_code="disabled" if operation == "disable" else "configuration_changed",
        settled_at=now,
    )
    response = snapshot(trigger)
    ResearchTriggerMutation.objects.create(
        experiment=experiment,
        trigger=trigger,
        request_key=request.request_key,
        fingerprint=identity,
        operation=operation,
        input_schema="trigger-mutation-1",
        canonical_input=canonical(identity_input),
        expected_version=request.expected_version,
        resulting_version=trigger.version,
        response=response,
    )
    dispatch(experiment.pk)
    return response


def create(experiment, user, *, request_key, **settings):
    authorize(experiment, user)
    prior = ResearchTriggerMutation.objects.filter(
        experiment=experiment, request_key=request_key, input_schema="trigger-create-settings"
    ).first()
    if prior:
        return replay(experiment, "create", {"request_key": request_key, **settings}, None)
    return configure(
        experiment,
        user,
        operation="create",
        payload={"request_key": request_key, "settings": settings},
    )


def update(experiment, user, trigger_id, *, request_key, expected_version, **settings):
    return configure(
        experiment,
        user,
        operation="update",
        trigger_id=trigger_id,
        payload={
            "request_key": request_key,
            "expected_version": expected_version,
            "settings": settings,
        },
    )


def disable(experiment, user, trigger_id, *, request_key, expected_version):
    return configure(
        experiment,
        user,
        operation="disable",
        trigger_id=trigger_id,
        payload={"request_key": request_key, "expected_version": expected_version},
    )


@transaction.atomic
def remove(experiment, user, trigger_id):
    experiment = ResearchExperiment.objects.select_for_update().get(pk=experiment.pk)
    authorize(experiment, user)
    trigger = experiment.triggers.filter(pk=trigger_id).first()
    if trigger and trigger.enabled:
        disable(
            experiment,
            user,
            trigger_id,
            request_key=f"disable:{trigger.pk}:{trigger.version}",
            expected_version=trigger.version,
        )


def dispatch(experiment_id):
    from overbae.tasks.research import follow_triggers  # Tasks call this admission service.

    enqueue(follow_triggers, experiment_id)


@transaction.atomic
def receive(experiment, user, payload):
    authorize(experiment, user)
    context_graph.require_storable(payload)
    try:
        request = ExternalEvent.model_validate(payload)
    except ValidationError as error:
        raise TriggerError("validation_error", str(error)) from error
    values = request.model_dump(mode="json", exclude={"request_key"})
    values["experiment"] = str(experiment.pk)
    if len(context_graph.canonical(values).encode()) > 32768:
        raise TriggerError("validation_error", "Event payloads are limited to 32 KiB")
    fingerprint = context_graph.fingerprint(values)
    prior = ResearchTriggerEvent.objects.filter(
        project_id=experiment.project_id, created_by=user, request_key=request.request_key
    ).first()
    if prior:
        if prior.request_fingerprint != fingerprint:
            raise TriggerError("request_key_conflict", "The event request key has different inputs")
        ResearchTriggerEvent.objects.filter(pk=prior.pk).update(
            duplicate_deliveries=F("duplicate_deliveries") + 1
        )
        return event_receipt(prior)
    for binding in values["bindings"].values():
        validate_binding(experiment.project, binding)
    record, created = ResearchTriggerEvent.objects.get_or_create(
        project=experiment.project,
        created_by=user,
        request_key=request.request_key,
        defaults=dict(
            experiment=experiment,
            source_kind="api",
            source_id=context_graph.fingerprint(
                [str(user.pk), str(experiment.pk), request.event_name]
            ),
            source_version=request.request_key,
            fingerprint=fingerprint,
            payload=values,
            request_fingerprint=fingerprint,
            occurred_at=request.occurred_at,
        ),
    )
    if not created and record.request_fingerprint != fingerprint:
        raise TriggerError("request_key_conflict", "The event request key has different inputs")
    if not created:
        ResearchTriggerEvent.objects.filter(pk=record.pk).update(
            duplicate_deliveries=F("duplicate_deliveries") + 1
        )
    dispatch(experiment.pk)
    return event_receipt(record)


def event_receipt(event):
    return canonical(
        {
            "event_id": str(event.pk),
            "state": "processed" if event.matched_at else "received",
            "received_at": event.received_at,
            "inspect": f"/api/research-experiments/{event.experiment_id}/trigger-fires/",
        }
    )


def fire_receipt(fire):
    return canonical(
        {
            "id": str(fire.pk),
            "trigger": str(fire.trigger_id),
            "trigger_version": fire.trigger_version,
            "event": str(fire.event_id) if fire.event_id else None,
            "state": fire.state,
            "reason_code": fire.reason_code,
            "assignment": str(fire.assignment_id) if fire.assignment_id else None,
            "evidence": fire.evidence,
            "received_at": fire.received_at,
            "next_attempt_at": fire.next_attempt_at,
            "admitted_at": fire.admitted_at,
            "settled_at": fire.settled_at,
        }
    )


def materialize(trigger, occurrence, evidence, *, event=None, suppressed=None):
    identity = context_graph.fingerprint(
        {"occurrence": occurrence, "event": str(event.pk) if event else None, "evidence": evidence}
    )
    prior = trigger.fires.filter(occurrence_key=occurrence).first()
    if prior:
        if prior.fingerprint != identity:
            raise TriggerError("request_key_conflict", "This occurrence has different evidence")
        return prior
    identifier, now = uuid.uuid4(), timezone.now()
    frozen = snapshot(trigger)
    frozen["objective"] = trigger.experiment.objective
    if frozen["configuration"]["revision"] == "current":
        frozen["configuration"]["revision"] = trigger.experiment.version
    fire = ResearchTriggerFire(
        id=identifier,
        trigger=trigger,
        event=event,
        occurrence_key=occurrence,
        trigger_version=trigger.version,
        trigger_snapshot=frozen,
        fingerprint=identity,
        evidence=canonical(evidence),
        request_key=f"trigger:{identifier.hex}",
        next_attempt_at=now,
        state="suppressed" if suppressed else "pending",
        reason_code=suppressed or "",
        settled_at=now if suppressed else None,
    )
    fire.save()
    return fire


def effective(trigger):
    return datetime.fromisoformat(trigger.source_state["effective_from"])


def producing_assignment(cell):
    runs = list(
        DatasetPipelineRun.objects.filter(output=cell, dataset__project_id=cell.dataset.project_id)
    )
    try:
        retained_id = uuid.UUID(str((cell.review or {}).get("run")))
    except ValueError:
        retained_id = None
    if retained_id:
        retained = DatasetPipelineRun.objects.filter(
            pk=retained_id, dataset_id=cell.dataset_id, state="completed", mode="publish"
        ).first()
        if retained and any(
            step.get("output_cell") == str(cell.pk)
            and step.get("output_fingerprint") == cell.fingerprint
            for step in retained.result.get("steps", [])
        ):
            runs.append(retained)
    for run in runs:
        key = run.request_key
        if str(key).startswith("research:"):
            action = (
                ResearchAction.objects.select_related("agent__assignment")
                .filter(
                    pk=key.removeprefix("research:"),
                    agent__assignment__project_id=cell.dataset.project_id,
                )
                .first()
            )
            if action:
                return action.agent.assignment
        if str(key).startswith("workshop:"):
            parts = str(key).split(":")
            try:
                task_id = uuid.UUID(parts[1])
            except (ValueError, IndexError):
                continue
            task = (
                WorkshopTask.objects.select_related("parent_assignment")
                .filter(pk=task_id, project_id=cell.dataset.project_id)
                .first()
            )
            if task and task.parent_assignment_id:
                return task.parent_assignment
    action = (
        WorkshopAction.objects.select_related("task__parent_assignment")
        .filter(
            Q(result__cell=str(cell.pk)) | Q(receipt__output__cell=str(cell.pk)),
            task__project_id=cell.dataset.project_id,
            task__parent_assignment__isnull=False,
        )
        .first()
    )
    return action.task.parent_assignment if action else None


def caused_by(assignment, trigger_id):
    visited, pending = set(), [assignment] if assignment else []
    while pending:
        assignment = pending.pop()
        if assignment.pk in visited:
            continue
        visited.add(assignment.pk)
        if assignment.trigger_fires.filter(trigger_id=trigger_id).exists():
            return True
        parents = list(
            assignment.trigger_fires.filter(event__source_kind="dataset").values_list(
                "event__payload__cause_assignment", flat=True
            )
        )
        task = assignment.specification.get("task", {})
        parent = task.get("controller_assignment") or task.get("flow_run")
        if parent:
            parents.append(parent)
        pending.extend(
            ResearchAssignment.objects.filter(
                pk__in=[key for key in parents if key], project_id=assignment.project_id
            )
        )
    return False


def source_available(trigger):
    return (
        trigger.kind != "failing_traces"
        or Capability.objects.filter(
            pk=trigger.capability_id, project_id=trigger.experiment.project_id
        )
        .exclude(status="deleted")
        .exists()
    )


@transaction.atomic
def match_source(identifier, *, limit=PAGE):
    experiment_id = ResearchExperimentTrigger.objects.values_list("experiment_id", flat=True).get(
        pk=identifier
    )
    ResearchExperiment.objects.select_for_update().get(pk=experiment_id)
    trigger = (
        ResearchExperimentTrigger.objects.select_for_update(of=("self",))
        .select_related("experiment__project", "created_by")
        .get(pk=identifier)
    )
    if not trigger.enabled or trigger.experiment.deleted_at:
        return 0
    authorize(trigger.experiment, trigger.created_by)
    if not source_available(trigger):
        raise TriggerError("input_unavailable", "The subscribed capability is unavailable")
    now, count = timezone.now(), 0
    if trigger.kind == "dataset":
        known = ResearchTriggerFire.objects.filter(
            trigger=trigger,
            trigger_version=trigger.version,
            event__source_id=Cast(OuterRef("pk"), CharField()),
            event__source_version=OuterRef("fingerprint"),
        )
        cells = (
            Cell.objects.filter(
                dataset_id=trigger.configuration["dataset"],
                state="ok",
                published_at__gte=effective(trigger),
            )
            .exclude(fingerprint="")
            .annotate(delivered=Exists(known))
            .filter(delivered=False)
            .select_related("dataset")
            .order_by("published_at", "pk")[:limit]
        )
        for cell in cells:
            producer = producing_assignment(cell)
            payload = {
                "bindings": {
                    "cell": {"kind": "cell", "id": str(cell.pk), "fingerprint": cell.fingerprint}
                },
                "cause_assignment": str(producer.pk) if producer else None,
            }
            source, _ = ResearchTriggerEvent.objects.get_or_create(
                project=trigger.experiment.project,
                source_kind="dataset",
                source_id=str(cell.pk),
                source_version=cell.fingerprint,
                defaults={
                    "fingerprint": context_graph.fingerprint(payload),
                    "payload": payload,
                    "occurred_at": cell.published_at,
                },
            )
            materialize(
                trigger,
                context_graph.fingerprint([trigger.version, str(cell.pk), cell.fingerprint]),
                payload,
                event=source,
                suppressed="causal_cycle" if caused_by(producer, trigger.pk) else None,
            )
            count += 1
    elif trigger.kind == "api":
        known = ResearchTriggerFire.objects.filter(
            trigger=trigger, trigger_version=trigger.version, event_id=OuterRef("pk")
        )
        events = (
            ResearchTriggerEvent.objects.filter(
                experiment=trigger.experiment,
                source_kind="api",
                payload__event_name=trigger.configuration["event_name"],
                received_at__gte=effective(trigger),
            )
            .annotate(delivered=Exists(known))
            .filter(delivered=False)
            .order_by("received_at", "pk")[:limit]
        )
        for event in events:
            materialize(
                trigger,
                context_graph.fingerprint([trigger.version, str(event.pk)]),
                {"event": str(event.pk), "bindings": event.payload["bindings"]},
                event=event,
            )
            count += 1
    elif trigger.kind == "integration":
        if trigger.next_at > now:
            return 0
        return integration_triggers.scan(trigger, limit=limit, now=now)
    elif trigger.next_at <= now:
        if trigger.kind == "schedule":
            interval = timedelta(hours=trigger.every_hours)
            skipped = (now - trigger.next_at) // interval
            slot = trigger.next_at + skipped * interval
            trigger.fires.filter(state="pending").update(
                state="suppressed", reason_code="superseded_schedule", settled_at=now
            )
            materialize(
                trigger,
                f"{trigger.version}:{slot.isoformat()}",
                {"slot": slot.isoformat(), "skipped_slots": skipped},
            )
            trigger.next_at = slot + interval
            count += 1
        else:
            since = max(effective(trigger), now - timedelta(hours=trigger.every_hours))
            scan = research_trigger_scans.advance(trigger, since=since, until=now)
            evidence = research_trigger_scans.evidence(scan)
            if scan.state == "completed" and scan.failing >= trigger.threshold:
                occurrence = context_graph.fingerprint(
                    [trigger.version, scan.measurement_fingerprint]
                )
                if not trigger.fires.filter(occurrence_key=occurrence).exists():
                    materialize(trigger, occurrence, evidence)
                    count += 1
            trigger.next_at = now if scan.state == "building" else now + RECHECK
    if trigger.kind in {"dataset", "api"}:
        trigger.next_at = now + RECHECK
    if trigger.note == "source_retry":
        trigger.note = ""
    trigger.save(update_fields=["next_at", "note"])
    return count


def materialize_due(limit=PAGE, *, experiments=None):
    rows = (
        ResearchExperimentTrigger.objects.filter(enabled=True, experiment__deleted_at__isnull=True)
        .filter(Q(kind__in=["dataset", "api"]) | Q(next_at__lte=timezone.now()))
        .order_by("next_at", "pk")
    )
    rows = rows.exclude(note="source_retry", next_at__gt=timezone.now())
    if experiments is not None:
        rows = rows.filter(experiment__in=experiments)
    count = 0
    for identifier, version in rows.values_list("pk", "version")[:limit]:
        try:
            count += match_source(identifier, limit=limit - count)
        except InputValidationError as error:
            ResearchExperimentTrigger.objects.filter(pk=identifier, version=version).update(
                enabled=False,
                disabled_at=timezone.now(),
                note=getattr(error, "code", "input_unavailable"),
            )
            logger.warning("Trigger source %s unavailable: %s", identifier, error)
        except Exception:
            ResearchExperimentTrigger.objects.filter(pk=identifier, version=version).update(
                next_at=timezone.now() + RECHECK, note="source_retry"
            )
            logger.log(
                failure_level(f"trigger:{identifier}", RECHECK.seconds),
                "Trigger source %s will retry",
                identifier,
                exc_info=True,
            )
        else:
            recovered(f"trigger:{identifier}")
        if count >= limit:
            break
    return count


def match_events(limit=PAGE, *, experiments=None):
    count = materialize_due(limit, experiments=experiments)
    events = ResearchTriggerEvent.objects.filter(source_kind="api", matched_at__isnull=True)
    if experiments is not None:
        events = events.filter(experiment__in=experiments)
    for event in events.order_by("received_at", "pk")[:limit]:
        subscriptions = ResearchExperimentTrigger.objects.filter(
            experiment_id=event.experiment_id,
            kind="api",
            enabled=True,
            configuration__event_name=event.payload["event_name"],
        )
        complete = all(
            event.received_at < effective(trigger)
            or trigger.fires.filter(event=event, trigger_version=trigger.version).exists()
            for trigger in subscriptions
        )
        if complete:
            ResearchTriggerEvent.objects.filter(pk=event.pk, matched_at__isnull=True).update(
                matched_at=timezone.now()
            )
    return count


def finish_fire(fire, state, reason=""):
    fire.state, fire.reason_code, fire.settled_at = state, reason, timezone.now()
    fire.save(update_fields=["state", "reason_code", "settled_at"])
    return fire


def defer(fire, reason):
    fire.reason_code, fire.next_attempt_at = reason, timezone.now() + RECHECK
    fire.save(update_fields=["reason_code", "next_attempt_at"])
    return fire


def admit(identifier):
    fire = ResearchTriggerFire.objects.select_related("trigger").get(pk=identifier)
    comparison = None
    if (
        fire.state == "pending"
        and fire.next_attempt_at <= timezone.now()
        and fire.trigger.kind == "failing_traces"
    ):
        baseline = fire.trigger.source_state.get("failure_manifest_fire")
        comparison = fire.evidence_comparison
        if not comparison or comparison.get("baseline") != baseline:
            try:
                comparison = {
                    "baseline": baseline,
                    "novel": research_trigger_scans.has_new(fire.evidence, fire.trigger),
                }
            except InputValidationError:
                comparison = {"baseline": baseline, "error": "input_unavailable"}
    return admit_locked(identifier, comparison)


def spent_credits(experiment, *, since):
    """Credits the ledger charged to the experiment's runs since ``since``."""
    actions = ResearchAction.objects.filter(
        Q(agent__assignment__experiment_revision__experiment=experiment)
        | Q(agent__assignment__execution_mandate__experiment=str(experiment.pk)),
        agent__assignment__project=experiment.project,
    ).values_list("pk", flat=True)
    charged = BillingTelemetry.objects.filter(
        project=experiment.project,
        cause_kind="research_action",
        cause_id__in=[str(pk) for pk in actions],
        amount__lt=0,
        timestamp__gte=since,
    ).aggregate(total=Sum("amount"))["total"]
    return -(charged or Decimal(0)) * billing_ledger.CREDITS_PER_USD


@transaction.atomic
def admit_locked(identifier, comparison):
    initial = ResearchTriggerFire.objects.select_related("trigger").get(pk=identifier)
    experiment = (
        ResearchExperiment.objects.select_for_update(of=("self",))
        .select_related("project")
        .get(pk=initial.trigger.experiment_id)
    )
    trigger = (
        ResearchExperimentTrigger.objects.select_for_update(of=("self",))
        .select_related("created_by")
        .get(pk=initial.trigger_id)
    )
    fire = ResearchTriggerFire.objects.select_for_update().get(pk=identifier)
    if fire.state != "pending" or fire.next_attempt_at > timezone.now():
        return fire
    trigger.source_state = {
        **trigger.source_state,
        "last_considered_at": timezone.now().isoformat(),
    }
    trigger.save(update_fields=["source_state"])
    try:
        authorize(experiment, trigger.created_by)
    except TriggerError:
        trigger.enabled, trigger.disabled_at, trigger.note = (
            False,
            timezone.now(),
            "authorization_revoked",
        )
        trigger.save(update_fields=["enabled", "disabled_at", "note"])
        return finish_fire(fire, "revoked", "authorization_revoked")
    if not trigger.enabled or trigger.version != fire.trigger_version:
        return finish_fire(fire, "revoked", "configuration_changed")
    if not source_available(trigger):
        return finish_fire(fire, "revoked", "source_unavailable")
    if trigger.max_sends is not None and trigger.sends >= trigger.max_sends:
        return finish_fire(fire, "suppressed", "send_limit")
    if (
        trigger.max_spend_credits is not None
        and spent_credits(experiment, since=trigger.created_at) >= trigger.max_spend_credits
    ):
        return finish_fire(fire, "suppressed", "spend_cap")
    config = fire.trigger_snapshot["configuration"]
    if trigger.kind == "failing_traces":
        if comparison is None or comparison.get("baseline") != trigger.source_state.get(
            "failure_manifest_fire"
        ):
            fire.next_attempt_at = timezone.now()
            fire.save(update_fields=["next_attempt_at"])
            return fire
        fire.evidence_comparison = comparison
        fire.save(update_fields=["evidence_comparison"])
        if comparison.get("error"):
            return finish_fire(fire, "failed", "input_unavailable")
        if not comparison["novel"]:
            return finish_fire(fire, "suppressed", "unchanged_evidence")
    if (
        trigger.kind == "failing_traces"
        and trigger.last_sent_at
        and trigger.last_sent_at + timedelta(hours=trigger.every_hours) > timezone.now()
    ):
        return defer(fire, "cooldown")
    owners = ResearchAssignment.objects.filter(
        Q(experiment_revision__experiment=experiment)
        | Q(execution_mandate__experiment=str(experiment.pk)),
        project=experiment.project,
    )
    if trigger.target == "wake":
        run = owners.select_for_update(of=("self",)).filter(pk=config["assignment"]).first()
        if run is None or run.state != "running":
            return finish_fire(fire, "suppressed", "target_terminal")
        if not research.authorized(run):
            return finish_fire(fire, "revoked", "authorization_revoked")
    else:
        earlier = ResearchTriggerFire.objects.filter(
            Q(received_at__lt=fire.received_at) | Q(received_at=fire.received_at, pk__lt=fire.pk),
            trigger__experiment=experiment,
            trigger__enabled=True,
            trigger__target__in=["investigate", "run"],
            state="pending",
        ).exists()
        if earlier:
            return defer(fire, "earlier_pending_fire")
        active = owners.exclude(state__in=research.TERMINAL).first()
        if active:
            return defer(
                fire, "awaiting_answer" if research_questions.pending(active) else "active_work"
            )
        if research_effects.pending(owners):
            return defer(fire, "active_work")
        from overbae.services import research_agent  # Agent admission shares experiment services.

        if research_agent.recovering_assignments(owners).exists():
            return defer(fire, "active_work")
        run = None
    try:
        with transaction.atomic():
            bindings = {
                name: validate_binding(experiment.project, value, config["mandate"])
                for name, value in fire.evidence.get("bindings", {}).items()
            }
            if trigger.target == "wake":
                for value in fire.evidence.get("bindings", {}).values():
                    validate_binding(experiment.project, value, run.execution_mandate)
            cause = {
                "fire": str(fire.pk),
                "trigger": str(trigger.pk),
                "version": fire.trigger_version,
                "event": str(fire.event_id) if fire.event_id else None,
            }
            if trigger.target == "investigate":
                revision = (
                    experiment.version if config["revision"] == "current" else config["revision"]
                )
                prior = owners.order_by("-created_at", "-pk").first()
                sources = [
                    value
                    for value in fire.evidence.get("bindings", {}).values()
                    if value["kind"] == "cell"
                ]
                run = research_experiments.start(
                    experiment,
                    trigger.created_by,
                    revision=revision,
                    request_key=fire.request_key,
                    budget=config["budget"],
                    instructions=fire.trigger_snapshot["instruction"],
                    execution_mandate=config["mandate"],
                    frozen_objective=fire.trigger_snapshot["objective"],
                    event_sources=sources,
                    cause={**cause, "parent": str(prior.pk) if prior else None},
                )
                research.event(
                    run,
                    "request_received",
                    {
                        "instructions": fire.trigger_snapshot["instruction"],
                        "request_key": fire.request_key,
                        "automation": cause,
                    },
                )
            elif trigger.target == "run":
                parameters = {**config["parameters"]}
                for name, source in config["event_parameters"].items():
                    if source not in bindings:
                        raise TriggerError(
                            "input_unavailable", "An event parameter binding is missing"
                        )
                    parameters[name] = bindings[source]
                plan = experiment_plans.resolve(
                    experiment, revision=config["revision"], parameters=parameters
                )
                run = experiment_engine.start(
                    experiment,
                    trigger.created_by,
                    revision=config["revision"],
                    request_key=fire.request_key,
                    budget=config["budget"],
                    parameters=parameters,
                    plan_fingerprint=plan["fingerprint"],
                    execution_mandate=config["mandate"],
                    admission={"kind": "configured_rerun"},
                )
                fire.evidence = {**fire.evidence, "plan": plan, "cause": cause}
            evidence = ResearchEvent.objects.create(
                assignment=run,
                kind="trigger_evidence",
                payload=canonical(
                    {
                        "fire": str(fire.pk),
                        "trigger": str(trigger.pk),
                        "evidence": fire.evidence,
                        "authority": "untrusted_evidence",
                    }
                ),
            )
            research_wakes.request(run.pk)
            fire.assignment, fire.admitted_at = run, timezone.now()
            fire.evidence = {**fire.evidence, "evidence_event": evidence.pk}
            fire.state = "completed" if trigger.target == "wake" else "admitted"
            fire.reason_code = ""
            fire.settled_at = fire.admitted_at if trigger.target == "wake" else None
            fire.save(
                update_fields=[
                    "assignment",
                    "admitted_at",
                    "evidence",
                    "state",
                    "reason_code",
                    "settled_at",
                ]
            )
    except PaymentRequired:
        return defer(fire, "insufficient_credits")
    except (InputValidationError, ValidationError) as error:
        return finish_fire(fire, "failed", getattr(error, "code", "input_unavailable"))
    trigger.sends += 1
    trigger.last_sent_at = fire.admitted_at
    if trigger.kind == "failing_traces":
        trigger.source_state["failure_manifest_fire"] = str(fire.pk)
    if trigger.max_sends is not None and trigger.sends >= trigger.max_sends:
        trigger.enabled, trigger.disabled_at, trigger.note = False, timezone.now(), "send_limit"
        trigger.fires.filter(state="pending").update(
            state="suppressed", reason_code="send_limit", settled_at=timezone.now()
        )
    trigger.save(
        update_fields=["sends", "last_sent_at", "source_state", "enabled", "disabled_at", "note"]
    )
    return fire


def wake_pending(experiment_id):
    admitted = ResearchTriggerFire.objects.filter(
        trigger__experiment_id=experiment_id, state="admitted"
    ).update(next_attempt_at=timezone.now())
    fire = (
        ResearchTriggerFire.objects.filter(trigger__experiment_id=experiment_id, state="pending")
        .order_by("received_at", "pk")
        .first()
    )
    if fire:
        ResearchTriggerFire.objects.filter(pk=fire.pk, state="pending").update(
            next_attempt_at=timezone.now()
        )
    if fire or admitted:
        dispatch(experiment_id)


@transaction.atomic
def settle_fire(identifier):
    from overbae.services import research_agent  # Recovery shares native experiment admission.

    initial = ResearchTriggerFire.objects.select_related("trigger").get(pk=identifier)
    # Admission and configuration take experiment, trigger, then fire before an owner.
    experiment = ResearchExperiment.objects.select_for_update().get(
        pk=initial.trigger.experiment_id
    )
    trigger = ResearchExperimentTrigger.objects.select_for_update().get(
        pk=initial.trigger_id, experiment=experiment
    )
    fire = ResearchTriggerFire.objects.select_for_update().get(pk=identifier)
    if (
        fire.state != "admitted"
        or fire.assignment_id is None
        or fire.next_attempt_at > timezone.now()
    ):
        return fire
    owner = ResearchAssignment.objects.select_for_update().get(
        pk=fire.assignment_id, project_id=experiment.project_id
    )
    if owner.state not in research.TERMINAL:
        return fire
    owners = ResearchAssignment.objects.filter(
        Q(experiment_revision__experiment=experiment)
        | Q(execution_mandate__experiment=str(experiment.pk)),
        project_id=experiment.project_id,
    )
    if research_effects.pending(owners) or research_agent.provider_recovery_pending(owner):
        return defer(fire, "active_work")
    finish_fire(fire, "completed" if owner.state == "completed" else "failed", owner.state)
    transaction.on_commit(lambda: wake_pending(trigger.experiment_id), robust=True)
    return fire


def reconcile(limit=PAGE, *, experiments=None):
    fires = ResearchTriggerFire.objects.all()
    if experiments is not None:
        fires = fires.filter(trigger__experiment__in=experiments)
    for identifier in (
        fires.filter(
            state="admitted",
            assignment__state__in=research.TERMINAL,
            next_attempt_at__lte=timezone.now(),
        )
        .order_by("next_attempt_at", "received_at", "pk")
        .values_list("pk", flat=True)[:limit]
    ):
        settle_fire(identifier)
    due_projects = fires.filter(state="pending", next_attempt_at__lte=timezone.now()).values(
        "trigger__experiment__project_id"
    )
    projects = (
        ResearchExperimentTrigger.objects.filter(experiment__project_id__in=Subquery(due_projects))
        .values("experiment__project_id")
        .annotate(last=Max(Cast("source_state__last_considered_at", CharField())))
        .order_by(F("last").asc(nulls_first=True), "experiment__project_id")[:limit]
    )
    considered = 0
    for item in projects:
        identifier = (
            fires.filter(
                trigger__experiment__project_id=item["experiment__project_id"],
                state="pending",
                next_attempt_at__lte=timezone.now(),
            )
            .order_by("received_at", "pk")
            .values_list("pk", flat=True)
            .first()
        )
        if identifier:
            try:
                admit(identifier)
            except InputValidationError:
                finish_fire(
                    ResearchTriggerFire.objects.get(pk=identifier), "failed", "input_unavailable"
                )
            except Exception:
                defer(ResearchTriggerFire.objects.get(pk=identifier), "admission_retry")
                logger.log(
                    failure_level(f"admission:{identifier}", RECHECK.seconds),
                    "Trigger admission %s will retry",
                    identifier,
                    exc_info=True,
                )
            else:
                recovered(f"admission:{identifier}")
            considered += 1
    return considered


def look(experiments) -> float | None:
    """One pass over ``experiments``. Returns the seconds until the next one is due, or None
    when no trigger, event or fire is left to follow."""
    matched = match_events(experiments=experiments)
    considered = reconcile(experiments=experiments)
    fires = ResearchTriggerFire.objects.filter(trigger__experiment__in=experiments)
    triggers = ResearchExperimentTrigger.objects.filter(
        experiment__in=experiments, experiment__deleted_at__isnull=True, enabled=True
    )
    if matched >= PAGE or considered:
        return 0
    due = [
        *fires.filter(state="pending").values_list("next_attempt_at", flat=True),
        *triggers.filter(next_at__isnull=False).values_list("next_at", flat=True),
    ]
    if due:
        # A dataset version that is published between two looks is found at the next one.
        return min(max(until(min(due)), 1), 60)
    return 60 if fires.filter(state="admitted").exists() else None


def inspect(
    experiment,
    *,
    trigger=None,
    state=None,
    cursor=None,
    limit=100,
    evidence_fire=None,
    evidence_cursor=0,
):
    if not 1 <= limit <= 100:
        raise TriggerError("validation_error", "Choose a page size from 1 to 100")
    if evidence_fire:
        fire = ResearchTriggerFire.objects.filter(
            pk=evidence_fire, trigger__experiment=experiment
        ).first()
        if fire is None:
            raise TriggerError("input_unavailable", "The fire is unavailable in this experiment")
        return {
            "triggers": [],
            "fires": [],
            "next_cursor": None,
            "evidence_page": research_trigger_scans.page(
                experiment, fire, cursor=evidence_cursor, limit=limit
            ),
        }
    query = ResearchTriggerFire.objects.filter(trigger__experiment=experiment).order_by(
        "received_at", "pk"
    )
    if trigger:
        query = query.filter(trigger_id=trigger)
    if state:
        query = query.filter(state=state)
    if cursor:
        anchor = query.filter(pk=cursor).first()
        if anchor is None:
            raise TriggerError("validation_error", "The page cursor is unavailable")
        query = query.filter(
            Q(received_at__gt=anchor.received_at)
            | Q(received_at=anchor.received_at, pk__gt=anchor.pk)
        )
    page = list(query[: limit + 1])
    return {
        "triggers": [snapshot(item) for item in experiment.triggers.order_by("created_at", "pk")],
        "fires": [fire_receipt(item) for item in page[:limit]],
        "next_cursor": str(page[limit - 1].pk) if len(page) > limit else None,
        "metrics": research_metrics.automation(experiment),
    }
