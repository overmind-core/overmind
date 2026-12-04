import json
import logging
from decimal import Decimal

from django.conf import settings
from django.db import connections, transaction
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.renderers import BaseRenderer, JSONRenderer
from rest_framework.response import Response

from overbae.api.scoping import project_ids_for
from overbae.api.workbench import ProjectPipelineViewSet
from overbae.core.errors import InputValidationError
from overbae.models import Experiment, ExperimentRun, ExperimentStep, ExperimentTrigger
from overbae.services.assistant import threads, turn
from overbae.services.experiments import catalog, describe, records, runs, system, triggers
from overbae.services.experiments import document as flow

logger = logging.getLogger(__name__)
PAGE = 50


class ExperimentRunSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    number = serializers.IntegerField()
    revision = serializers.IntegerField()
    state = serializers.ChoiceField(ExperimentRun.State.choices)
    origin = serializers.ChoiceField(ExperimentRun.Origin.choices)
    created_at = serializers.DateTimeField()
    ended_at = serializers.DateTimeField(allow_null=True)
    reason = serializers.CharField(allow_blank=True)


class ExperimentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    project = serializers.UUIDField()
    name = serializers.CharField()
    objective = serializers.CharField(allow_blank=True)
    version = serializers.IntegerField()
    running = serializers.BooleanField()
    runs = serializers.IntegerField()
    last_run = ExperimentRunSummarySerializer(allow_null=True)
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


class ExperimentProblemSerializer(serializers.Serializer):
    node = serializers.CharField(allow_null=True)
    message = serializers.CharField()


class ExperimentTriggerSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    kind = serializers.ChoiceField(ExperimentTrigger.Kind.choices)
    instruction = serializers.CharField()
    hours = serializers.IntegerField()
    capability = serializers.UUIDField(allow_null=True)
    threshold = serializers.IntegerField(allow_null=True)
    sends = serializers.IntegerField()
    max_sends = serializers.IntegerField()
    max_spend_credits = serializers.DecimalField(max_digits=12, decimal_places=2, allow_null=True)
    next_at = serializers.DateTimeField(allow_null=True)
    last_sent_at = serializers.DateTimeField(allow_null=True)


class PinnedDatasetSerializer(serializers.Serializer):
    cell = serializers.UUIDField()
    dataset = serializers.UUIDField()
    name = serializers.CharField()
    rows = serializers.IntegerField()


class ProposalChangeSerializer(serializers.Serializer):
    node = serializers.CharField()
    title = serializers.CharField()
    key = serializers.CharField()
    # Any JSON value the stage setting takes; null where the setting is absent.
    before = serializers.JSONField(allow_null=True)
    after = serializers.JSONField(allow_null=True)
    # A dataset version's dataset name, where the value is one.
    before_label = serializers.CharField(allow_null=True)
    after_label = serializers.CharField(allow_null=True)


class ProposalSerializer(serializers.Serializer):
    sequence = serializers.IntegerField()
    changes = ProposalChangeSerializer(many=True)


class SpendSerializer(serializers.Serializer):
    spent_credits = serializers.FloatField()
    not_attributed = serializers.ListField(child=serializers.CharField())


class ExperimentDetailSerializer(ExperimentSerializer):
    revision = serializers.IntegerField(help_text="The revision shown; 0 before the first save.")
    document = serializers.JSONField()
    problems = ExperimentProblemSerializer(many=True)
    datasets = PinnedDatasetSerializer(many=True, help_text="The dataset versions stages pin.")
    notes = serializers.CharField(allow_blank=True)
    spend = SpendSerializer()
    proposals = ProposalSerializer(many=True)
    run_list = ExperimentRunSummarySerializer(many=True)
    triggers = ExperimentTriggerSerializer(many=True)
    thread = serializers.UUIDField()


class ExperimentStepSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    node = serializers.CharField()
    attempt = serializers.IntegerField()
    state = serializers.CharField()
    inputs = serializers.JSONField()
    outputs = serializers.JSONField()
    receipts = serializers.JSONField()
    calls = serializers.JSONField()
    error = serializers.CharField(allow_blank=True)
    report = serializers.JSONField(
        help_text="Once ended: tool, action, duration_seconds and, unless it completed, "
        "failure {code, retryable, exception}."
    )
    reused_from = serializers.UUIDField(allow_null=True)
    started_at = serializers.DateTimeField(allow_null=True)
    ended_at = serializers.DateTimeField(allow_null=True)
    children = ExperimentRunSummarySerializer(many=True)


class ExperimentRunSerializer(ExperimentRunSummarySerializer):
    experiment = serializers.UUIDField()
    parameters = serializers.JSONField()
    deadline = serializers.DateTimeField()
    checked_at = serializers.DateTimeField(allow_null=True)
    plan = serializers.JSONField()
    outputs = serializers.JSONField()
    label = serializers.CharField(allow_blank=True)
    parent_step = serializers.UUIDField(allow_null=True)
    created_by = serializers.EmailField()
    steps = ExperimentStepSerializer(many=True)


class StagePortSerializer(serializers.Serializer):
    name = serializers.CharField()
    type = serializers.CharField()
    required = serializers.BooleanField()
    many = serializers.BooleanField()


class StageKindSerializer(serializers.Serializer):
    kind = serializers.CharField()
    label = serializers.CharField()
    group = serializers.CharField()
    description = serializers.CharField()
    inputs = StagePortSerializer(many=True)
    outputs = StagePortSerializer(many=True)
    settings = serializers.JSONField()
    required = serializers.ListField(child=serializers.CharField())
    tool = serializers.CharField(allow_null=True)


class ExperimentPlanEntrySerializer(serializers.Serializer):
    node = serializers.CharField()
    kind = serializers.CharField()
    title = serializers.CharField()
    action = serializers.CharField(help_text="reference, decide, reuse or execute")
    reason = serializers.CharField()
    tool = serializers.CharField(required=False, allow_null=True)
    reuse_step = serializers.UUIDField(required=False)
    flow = serializers.CharField(required=False, allow_blank=True)


class ExperimentPlanSerializer(serializers.Serializer):
    revision = serializers.IntegerField()
    parameters = serializers.JSONField()
    entries = ExperimentPlanEntrySerializer(many=True)
    executions = serializers.IntegerField()
    reused = serializers.IntegerField()
    resources = serializers.DictField(child=serializers.IntegerField())
    deadline_hours = serializers.IntegerField()
    cost = serializers.FloatField(allow_null=True)
    fingerprint = serializers.CharField()


class ExperimentListQuerySerializer(serializers.Serializer):
    project = serializers.UUIDField()
    search = serializers.CharField(required=False, allow_blank=True, default="")
    offset = serializers.IntegerField(min_value=0, default=0)


class ExperimentDetailQuerySerializer(serializers.Serializer):
    revision = serializers.IntegerField(min_value=1, required=False)


class ExperimentCreateSerializer(serializers.Serializer):
    project = serializers.UUIDField()
    name = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    objective = serializers.CharField(
        max_length=20000, required=False, allow_blank=True, default=""
    )
    message = serializers.CharField(max_length=20000, required=False, allow_blank=True, default="")
    cells = serializers.ListField(child=serializers.UUIDField(), max_length=20, default=list)
    request_key = serializers.CharField(max_length=128)


class ExperimentRenameSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)


class ExperimentReviseSerializer(serializers.Serializer):
    document = serializers.JSONField()
    expected_version = serializers.IntegerField(min_value=0)
    request_key = serializers.CharField(max_length=128)


class RevisionChangeSerializer(serializers.Serializer):
    label = serializers.CharField()
    detail = serializers.CharField()


class ExperimentRevisionSerializer(serializers.Serializer):
    number = serializers.IntegerField()
    note = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()
    created_by = serializers.EmailField(allow_null=True)
    restored_from = serializers.IntegerField(allow_null=True)
    changes = RevisionChangeSerializer(many=True)


class ExperimentRestoreSerializer(serializers.Serializer):
    revision = serializers.IntegerField(min_value=1)
    expected_version = serializers.IntegerField(min_value=0)
    request_key = serializers.CharField(max_length=128)


class ExperimentRunOptionsSerializer(serializers.Serializer):
    revision = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    parameters = serializers.DictField(default=dict)
    reuse_run = serializers.UUIDField(required=False, allow_null=True, default=None)
    rerun_from = serializers.ListField(child=serializers.CharField(), max_length=100, default=list)


class ExperimentStartSerializer(ExperimentRunOptionsSerializer):
    plan = serializers.CharField(max_length=64)
    request_key = serializers.CharField(max_length=128)
    max_hours = serializers.IntegerField(min_value=1, max_value=168, required=False, default=None)


class ProposalDecisionSerializer(serializers.Serializer):
    apply = serializers.BooleanField()


class ExperimentTriggerInputSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(ExperimentTrigger.Kind.choices)
    instruction = serializers.CharField(max_length=8000)
    hours = serializers.IntegerField(min_value=1, max_value=720)
    max_sends = serializers.IntegerField(min_value=1, max_value=100)
    max_spend_credits = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("1"), required=False, default=None
    )
    capability = serializers.UUIDField(required=False, allow_null=True, default=None)
    threshold = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)


class EventStreamRenderer(BaseRenderer):
    media_type = "text/event-stream"
    format = "txt"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return data


def _refused(exc: InputValidationError):
    return ValidationError({"detail": exc.detail})


def owned_experiment(request, pk) -> Experiment:
    """An experiment of a project the caller belongs to and the credential reaches."""
    return get_object_or_404(
        Experiment.objects.select_related("project", "assistant_thread"),
        pk=pk,
        deleted_at=None,
        project__is_active=True,
        project__memberships__user=request.user,
        project_id__in=project_ids_for(request.user, request.auth),
    )


class ExperimentViewSet(ProjectPipelineViewSet):
    """Experiments: saved flows of stages, their runs, triggers and live channel. The
    conversation is an assistant thread (``thread``)."""

    def _experiment(self, pk) -> Experiment:
        return owned_experiment(self.request, pk)

    def _detail(self, found: Experiment, number=None):
        saved = records.revision(found, number)
        if number is not None and saved is None:
            raise ValidationError({"revision": "The experiment has no such revision."})
        document = saved.document if saved else flow.EMPTY
        listed = found.runs.filter(parent=None).select_related("revision").order_by("-number")
        return ExperimentDetailSerializer(
            {
                **describe.experiment(found),
                "revision": saved.number if saved else 0,
                "document": document,
                "problems": flow.problems(document),
                "datasets": records.pinned_datasets(found.project, document),
                "notes": found.notes,
                "spend": describe.spend(found),
                "proposals": records.proposals(found),
                "run_list": [describe.summary(run) for run in listed[:PAGE]],
                "triggers": describe.triggers(found),
                "thread": found.assistant_thread.pk,
            }
        ).data

    @extend_schema(
        parameters=[ExperimentListQuerySerializer], responses=ExperimentSerializer(many=True)
    )
    def list(self, request):
        """The project's experiments, newest change first: 50 from ``offset``. A full page
        means more may follow."""
        query = ExperimentListQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        values = query.validated_data
        found = Experiment.objects.filter(project=self.project(values["project"]), deleted_at=None)
        for word in values["search"].split():
            found = found.filter(name__icontains=word)
        offset = values["offset"]
        page = found.order_by("-updated_at")[offset : offset + PAGE]
        return Response(ExperimentSerializer(describe.experiments(list(page)), many=True).data)

    @extend_schema(request=ExperimentCreateSerializer, responses={201: ExperimentDetailSerializer})
    def create(self, request):
        body = ExperimentCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        values = body.validated_data
        project = self.project(values["project"])
        try:
            with transaction.atomic():
                found = records.create(
                    project,
                    request.user,
                    name=values["name"],
                    objective=values["objective"] or values["message"],
                    request_key=values["request_key"],
                    # Attached data starts the flow, so the canvas shows what the agent reads.
                    document=records.data_stages(project, values["cells"])
                    if values["cells"]
                    else None,
                )
                # Data dropped without a message lands with no agent turn and no cost.
                if values["message"].strip():
                    threads.send(
                        found.assistant_thread,
                        request.user,
                        request_key=f"create:{values['request_key']}",
                        text=values["message"],
                        cells=values["cells"],
                    )
                    turn.wake(found.assistant_thread)
        except InputValidationError as exc:
            raise _refused(exc) from None
        return Response(self._detail(found), status=201)

    @extend_schema(
        parameters=[ExperimentDetailQuerySerializer], responses=ExperimentDetailSerializer
    )
    def retrieve(self, request, pk=None):
        query = ExperimentDetailQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(self._detail(self._experiment(pk), query.validated_data.get("revision")))

    @extend_schema(request=ExperimentRenameSerializer, responses=ExperimentDetailSerializer)
    def partial_update(self, request, pk=None):
        body = ExperimentRenameSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            found = records.rename(self._experiment(pk), body.validated_data["name"])
        except InputValidationError as exc:
            raise _refused(exc) from None
        return Response(self._detail(found))

    @extend_schema(responses={204: None})
    def destroy(self, request, pk=None):
        records.delete(self._experiment(pk))
        return Response(status=204)

    @extend_schema(responses=StageKindSerializer(many=True))
    @action(detail=False, methods=["get"])
    def catalog(self, request):
        """The stage kinds a flow is made of."""
        return Response(StageKindSerializer(catalog.describe(), many=True).data)

    @extend_schema(request=ExperimentReviseSerializer, responses=ExperimentDetailSerializer)
    @action(detail=True, methods=["post"])
    def revise(self, request, pk=None):
        found = self._experiment(pk)
        body = ExperimentReviseSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            records.revise(found, request.user, **body.validated_data)
        except InputValidationError as exc:
            raise _refused(exc) from None
        found.refresh_from_db()
        return Response(self._detail(found))

    @extend_schema(responses=ExperimentRevisionSerializer(many=True))
    @action(detail=True, methods=["get"])
    def revisions(self, request, pk=None):
        """The newest 100 revisions, each with its note and its changes."""
        found = self._experiment(pk)
        return Response(ExperimentRevisionSerializer(records.history(found), many=True).data)

    @extend_schema(request=ExperimentRestoreSerializer, responses=ExperimentDetailSerializer)
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None):
        found = self._experiment(pk)
        body = ExperimentRestoreSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        try:
            records.restore(
                found,
                request.user,
                number=data["revision"],
                expected_version=data["expected_version"],
                request_key=data["request_key"],
            )
        except InputValidationError as exc:
            raise _refused(exc) from None
        found.refresh_from_db()
        return Response(self._detail(found))

    @extend_schema(request=ExperimentRunOptionsSerializer, responses=ExperimentPlanSerializer)
    @action(detail=True, methods=["post"])
    def plan(self, request, pk=None):
        found = self._experiment(pk)
        body = ExperimentRunOptionsSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            return Response(ExperimentPlanSerializer(runs.plan(found, **body.validated_data)).data)
        except InputValidationError as exc:
            raise _refused(exc) from None

    @extend_schema(request=ExperimentStartSerializer, responses={201: ExperimentRunSerializer})
    @action(detail=True, methods=["post"])
    def run(self, request, pk=None):
        found = self._experiment(pk)
        body = ExperimentStartSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        values = dict(body.validated_data)
        try:
            started = runs.start(
                found,
                request.user,
                origin=ExperimentRun.Origin.CONSOLE,
                plan_fingerprint=values.pop("plan"),
                **values,
            )
        except InputValidationError as exc:
            raise _refused(exc) from None
        return Response(ExperimentRunSerializer(describe.run(started)).data, status=201)

    @extend_schema(
        request=ExperimentTriggerInputSerializer,
        responses={201: ExperimentTriggerSerializer(many=True)},
    )
    @action(detail=True, methods=["post"])
    def triggers(self, request, pk=None):
        found = self._experiment(pk)
        body = ExperimentTriggerInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            triggers.create(found, request.user, **body.validated_data)
        except InputValidationError as exc:
            raise _refused(exc) from None
        return Response(
            ExperimentTriggerSerializer(describe.triggers(found), many=True).data, status=201
        )

    @extend_schema(request=ProposalDecisionSerializer, responses=ExperimentDetailSerializer)
    @action(detail=True, methods=["post"], url_path=r"proposals/(?P<sequence>[0-9]+)")
    def proposal(self, request, pk=None, sequence=None):
        """Apply the agent's proposal as your own revision, or dismiss it."""
        found = self._experiment(pk)
        body = ProposalDecisionSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            records.resolve_proposal(
                found, request.user, int(sequence), apply=body.validated_data["apply"]
            )
        except InputValidationError as exc:
            raise _refused(exc) from None
        found.refresh_from_db()
        return Response(self._detail(found))

    @extend_schema(request=None, responses={204: None})
    @action(detail=True, methods=["delete"], url_path=r"triggers/(?P<trigger>[0-9a-f-]{36})")
    def remove_trigger(self, request, pk=None, trigger=None):
        found = self._experiment(pk)
        triggers.remove(get_object_or_404(found.triggers, pk=trigger, deleted_at=None))
        return Response(status=204)

    def get_renderers(self):
        if getattr(self, "action", None) == "stream":
            return [EventStreamRenderer(), JSONRenderer()]
        return super().get_renderers()

    @extend_schema(summary="Experiment event stream (SSE): what changed and the reply so far")
    @action(detail=True, methods=["get"])
    def stream(self, request, pk=None):
        channel = records.channel(self._experiment(pk).pk)

        # Must stay a native async generator: under ASGI a sync generator sends an empty body.
        async def event_stream():
            import redis.asyncio as aredis
            from asgiref.sync import sync_to_async

            await sync_to_async(connections.close_all)()
            client = aredis.from_url(settings.CELERY_BROKER_URL, decode_responses=True)
            pubsub = client.pubsub()
            try:
                await pubsub.subscribe(channel)
                await pubsub.get_message(timeout=5.0)
                yield f"data: {json.dumps({'type': 'connected'})}\n\n"
                idle = 0.0
                while True:
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=5.0)
                    if message is None:
                        idle += 5.0
                        if idle >= 15.0:
                            idle = 0.0
                            yield ": ping\n\n"
                        continue
                    idle = 0.0
                    yield f"data: {message['data']}\n\n"
            finally:
                try:
                    await pubsub.unsubscribe(channel)
                    await pubsub.aclose()
                    await client.aclose()
                except Exception:  # noqa: BLE001
                    logger.debug("experiment stream teardown failed", exc_info=True)

        response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


class ExperimentRunQuerySerializer(serializers.Serializer):
    experiment = serializers.UUIDField()
    offset = serializers.IntegerField(min_value=0, default=0)


class ExperimentRunViewSet(ProjectPipelineViewSet):
    def _run(self, pk) -> ExperimentRun:
        return get_object_or_404(
            ExperimentRun.objects.select_related("experiment", "revision", "created_by"),
            pk=pk,
            experiment__deleted_at=None,
            experiment__project__is_active=True,
            experiment__project__memberships__user=self.request.user,
            experiment__project_id__in=project_ids_for(self.request.user, self.request.auth),
        )

    @extend_schema(
        parameters=[ExperimentRunQuerySerializer],
        responses=ExperimentRunSummarySerializer(many=True),
    )
    def list(self, request):
        """An experiment's runs, children included, newest first: 50 from ``offset``."""
        query = ExperimentRunQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        values = query.validated_data
        found = owned_experiment(request, values["experiment"])
        page = found.runs.select_related("revision").order_by("-number")[
            values["offset"] : values["offset"] + PAGE
        ]
        return Response(
            ExperimentRunSummarySerializer([describe.summary(run) for run in page], many=True).data
        )

    @extend_schema(responses=ExperimentRunSerializer)
    def retrieve(self, request, pk=None):
        return Response(ExperimentRunSerializer(describe.run(self._run(pk))).data)

    @extend_schema(request=None, responses={202: ExperimentRunSerializer})
    @action(detail=True, methods=["post"])
    def stop(self, request, pk=None):
        return Response(
            ExperimentRunSerializer(describe.run(runs.stop(self._run(pk)))).data, status=202
        )

    @extend_schema(request=None, responses={202: ExperimentRunSerializer})
    @action(detail=True, methods=["post"])
    def retry(self, request, pk=None):
        try:
            retried = runs.retry(self._run(pk), request.user)
        except InputValidationError as exc:
            raise _refused(exc) from None
        return Response(ExperimentRunSerializer(describe.run(retried)).data, status=202)


class SystemRowsSerializer(serializers.Serializer):
    label = serializers.CharField(allow_blank=True)
    # Each row whole, as its dataset holds it, with ``source_row``.
    rows = serializers.ListField(child=serializers.JSONField())


class SystemOutputSerializer(serializers.Serializer):
    source_row = serializers.IntegerField(min_value=0)
    output = serializers.JSONField(allow_null=True)


class SystemRepositorySerializer(serializers.Serializer):
    remote = serializers.CharField(max_length=500, required=False, allow_blank=True)
    commit = serializers.CharField(max_length=64, required=False, allow_blank=True)
    dirty = serializers.BooleanField(required=False)


class SystemOutputsSerializer(serializers.Serializer):
    outputs = SystemOutputSerializer(many=True, max_length=2000)
    repository = SystemRepositorySerializer(required=False, default=dict)


class SystemImportSerializer(serializers.Serializer):
    run = serializers.UUIDField(help_text="The import that ends the stage's wait.")


class ExperimentStepViewSet(ProjectPipelineViewSet):
    """A Your-system stage: its rows for ``overmind run``, and the outputs it returns."""

    def _step(self, pk) -> ExperimentStep:
        return get_object_or_404(
            ExperimentStep.objects.select_related("run__revision", "run__experiment"),
            pk=pk,
            run__experiment__deleted_at=None,
            run__experiment__project__is_active=True,
            run__experiment__project__memberships__user=self.request.user,
            run__experiment__project_id__in=project_ids_for(self.request.user, self.request.auth),
        )

    @extend_schema(responses=SystemRowsSerializer)
    @action(detail=True, methods=["get"])
    def rows(self, request, pk=None):
        try:
            return Response(SystemRowsSerializer(system.rows(self._step(pk))).data)
        except InputValidationError as exc:
            raise _refused(exc) from None

    @extend_schema(request=SystemOutputsSerializer, responses={201: SystemImportSerializer})
    @action(detail=True, methods=["post"])
    def outputs(self, request, pk=None):
        body = SystemOutputsSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        values = body.validated_data
        try:
            run = system.send(self._step(pk), request.user, values["outputs"], values["repository"])
        except InputValidationError as exc:
            raise _refused(exc) from None
        return Response({"run": run}, status=201)
