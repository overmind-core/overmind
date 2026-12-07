import asyncio
import json
import time
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connections, transaction
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, extend_schema_field
from pydantic import ValidationError as ContractError
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from overbae.api.eval_serializers import EvalCriterionSerializer
from overbae.api.scoping import project_ids_for
from overbae.api.workbench import PipelineRunSerializer
from overbae.api.workshop_agent import WorkshopMessageControlSerializer, WorkshopMessageSerializer
from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import (
    Capability,
    Project,
    ResearchAssignment,
    ResearchExperiment,
    ResearchExperimentTrigger,
)
from overbae.services import (
    experiment_conversation,
    experiment_engine,
    experiment_operator,
    experiment_plans,
    experiment_source,
    integration_triggers,
    research,
    research_experiments,
    research_triggers,
)
from overbae.services.research_contract import ResearchBudget
from overbae.tasks.research import advance_flow


class ExperimentActivityQuerySerializer(serializers.Serializer):
    before = serializers.IntegerField(min_value=1, required=False)


class ExperimentMonitorAgentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    assignment = serializers.UUIDField()
    role = serializers.CharField()
    state = serializers.CharField()
    active = serializers.BooleanField()
    activity = serializers.DictField()
    tool = serializers.CharField(allow_blank=True)
    updated_at = serializers.DateTimeField()


class ExperimentActivitySerializer(serializers.Serializer):
    agents = ExperimentMonitorAgentSerializer(many=True)
    entries = serializers.ListField(child=serializers.DictField())
    next_before = serializers.IntegerField(allow_null=True)


class ExperimentCreateSerializer(serializers.Serializer):
    project = serializers.UUIDField()
    name = serializers.CharField(max_length=255)
    objective = serializers.CharField(max_length=16000)
    cells = serializers.ListField(child=serializers.UUIDField(), max_length=30)
    request_key = serializers.CharField(max_length=48)
    document = serializers.JSONField(required=False)


class ExperimentMessageInputSerializer(serializers.Serializer):
    question = serializers.UUIDField(required=False)
    approved = serializers.BooleanField(required=False)
    # The criteria the user kept and edited in an eval set review.
    criteria = EvalCriterionSerializer(many=True, required=False, max_length=50)
    text = serializers.CharField(max_length=8000)
    request_key = serializers.CharField(max_length=48)


class ExperimentRevisionInputSerializer(serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)
    document = serializers.JSONField()
    note = serializers.CharField(max_length=2000, default="", allow_blank=True)
    request_key = serializers.CharField(max_length=100)


class ExperimentCodeQuerySerializer(serializers.Serializer):
    revision = serializers.IntegerField(min_value=1)
    node = serializers.CharField(max_length=600)


class ExperimentRetainedSourceQuerySerializer(ExperimentCodeQuerySerializer):
    run = serializers.UUIDField(required=False)


class ExperimentCodeInputSerializer(serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)
    node = serializers.CharField(max_length=600)
    files = serializers.DictField(
        child=serializers.CharField(trim_whitespace=False, allow_blank=True)
    )
    manifest = serializers.JSONField()
    request_key = serializers.CharField(max_length=100)


class ExperimentCodeSerializer(serializers.Serializer):
    experiment = serializers.UUIDField()
    revision = serializers.IntegerField()
    node = serializers.CharField()
    owner = serializers.CharField()
    kind = serializers.ChoiceField(choices=["preparation", "training", "unsupported"])
    editable = serializers.BooleanField()
    reason = serializers.CharField(allow_blank=True)
    files = serializers.DictField(child=serializers.CharField(allow_blank=True))
    manifest = serializers.JSONField()
    fingerprint = serializers.CharField()
    pipeline = serializers.UUIDField(allow_null=True)
    package = serializers.UUIDField(allow_null=True)
    steps = serializers.ListField(child=serializers.DictField())


class ExperimentPreviewInputSerializer(ExperimentCodeQuerySerializer):
    step = serializers.CharField(max_length=64)
    parameters = serializers.DictField(required=False)
    preview_rows = serializers.IntegerField(min_value=1, max_value=1000, default=100)
    reuse_run = serializers.UUIDField(required=False)
    request_key = serializers.CharField(max_length=100)


class ExperimentPreviewQuerySerializer(serializers.Serializer):
    node = serializers.CharField(max_length=600)


class ExperimentPreviewSerializer(PipelineRunSerializer):
    context = serializers.DictField(required=False)


def run_budget():
    return ResearchBudget().model_dump(mode="json")


class ExperimentPlanInputSerializer(serializers.Serializer):
    revision = serializers.IntegerField(min_value=1)
    parameters = serializers.DictField(default=dict)
    reuse_run = serializers.UUIDField(required=False)
    rerun_from = serializers.ListField(
        child=serializers.CharField(max_length=100), max_length=100, required=False
    )


class ExperimentPlanSerializer(serializers.Serializer):
    fingerprint = serializers.CharField()
    experiment = serializers.UUIDField()
    revision = serializers.IntegerField()
    head_version = serializers.IntegerField()
    definition = serializers.CharField()
    parameters = serializers.DictField()
    inputs = serializers.ListField(child=serializers.DictField())
    entries = serializers.ListField(child=serializers.DictField())
    node_attempts = serializers.IntegerField()
    resources = serializers.DictField(child=serializers.IntegerField())
    reuse_run = serializers.UUIDField(allow_null=True)
    rerun_from = serializers.ListField(child=serializers.CharField())
    cost_usd = serializers.FloatField(allow_null=True)
    cost_note = serializers.CharField()
    job_note = serializers.CharField()


class ExperimentRunInputSerializer(ExperimentPlanInputSerializer):
    plan_fingerprint = serializers.CharField(max_length=64, required=False)
    request_key = serializers.CharField(max_length=48)
    budget = serializers.JSONField(default=run_budget)
    instructions = serializers.CharField(max_length=8000, default="", allow_blank=True)
    operator = serializers.ChoiceField(
        choices=experiment_operator.AUTONOMY, default="suggest", allow_null=True
    )

    def validate_budget(self, value):
        try:
            return ResearchBudget.model_validate(value).model_dump(mode="json")
        except ContractError as exc:
            raise serializers.ValidationError("Supply valid execution limits") from exc


class ExperimentStopInputSerializer(serializers.Serializer):
    run = serializers.UUIDField()


class ExperimentRetryInputSerializer(ExperimentStopInputSerializer):
    request_key = serializers.CharField(max_length=48)


class ExperimentSourceQuerySerializer(serializers.Serializer):
    project = serializers.UUIDField()


class ExperimentSourceSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    dataset = serializers.UUIDField()
    name = serializers.CharField()
    title = serializers.CharField()
    version = serializers.IntegerField()
    fingerprint = serializers.CharField()
    available = serializers.BooleanField()
    reason = serializers.CharField(allow_blank=True)


class ExecutionSourceSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=[
            "cell",
            "artifact",
            "campaign",
            "dataset",
            "capability",
            "asset",
            "run",
            "connector",
        ]
    )
    id = serializers.UUIDField()
    fingerprint = serializers.RegexField("^[a-f0-9]{64}$", required=False, allow_null=True)
    descendants = serializers.BooleanField(required=False)


class ExecutionMandateSerializer(serializers.Serializer):
    authority = serializers.ChoiceField(choices=["observe", "act"])
    families = serializers.ListField(
        child=serializers.ChoiceField(
            choices=["read", "author", "prepare", "train", "evaluate", "serve", "qualify"]
        ),
        min_length=1,
        max_length=7,
    )
    experiment = serializers.UUIDField(required=False, allow_null=True)
    sources = ExecutionSourceSerializer(many=True, required=False)
    constraints = serializers.DictField(required=False)


@extend_schema_field(
    {"oneOf": [{"type": "integer", "minimum": 1}, {"type": "string", "enum": ["current"]}]}
)
class TriggerRevisionField(serializers.JSONField):
    pass


class IntegrationConditionSerializer(serializers.Serializer):
    field = serializers.CharField(max_length=64)
    operator = serializers.CharField(max_length=32)
    value = serializers.JSONField()


class IntegrationRuleSerializer(serializers.Serializer):
    partner = serializers.ChoiceField(choices=["openrouter"])
    event = serializers.ChoiceField(choices=["model_added"])
    conditions = IntegrationConditionSerializer(many=True, required=False)
    include_existing = serializers.BooleanField(default=False)


class IntegrationEventSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()
    fields = serializers.DictField()


class IntegrationPartnerSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()
    connected = serializers.BooleanField()
    events = IntegrationEventSerializer(many=True)


class IntegrationPreviewSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    matched = serializers.IntegerField()
    models = serializers.ListField(child=serializers.DictField())


class TriggerConfigurationSerializer(serializers.Serializer):
    integration = IntegrationRuleSerializer(required=False, allow_null=True)
    mandate = ExecutionMandateSerializer()
    budget = serializers.DictField(required=False)
    revision = TriggerRevisionField(required=False)
    assignment = serializers.UUIDField(required=False, allow_null=True)
    parameters = serializers.DictField(required=False)
    event_parameters = serializers.DictField(child=serializers.CharField(), required=False)
    dataset = serializers.UUIDField(required=False, allow_null=True)
    event_name = serializers.CharField(required=False, allow_null=True, max_length=100)


class ExperimentTriggerInputSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=ResearchExperimentTrigger.Kind.choices)
    target = serializers.ChoiceField(choices=["investigate", "wake", "run"])
    instruction = serializers.CharField(max_length=8000)
    every_hours = serializers.IntegerField(
        min_value=1, max_value=8760, required=False, allow_null=True
    )
    max_sends = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    max_spend_credits = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
        allow_null=True,
    )
    capability = serializers.UUIDField(required=False, allow_null=True)
    threshold = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    configuration = TriggerConfigurationSerializer()
    enabled = serializers.BooleanField(required=False)
    expected_version = serializers.IntegerField(required=False, min_value=1)
    request_key = serializers.CharField(max_length=100)

    def to_internal_value(self, data):
        # The domain validates the retained schema before parsing new settings on keyed replay.
        if not isinstance(data, dict):
            raise ValidationError(
                {"code": "validation_error", "detail": "Supply a trigger request object"}
            )
        if not isinstance(data.get("request_key"), str) or not 1 <= len(data["request_key"]) <= 128:
            raise ValidationError(
                {"code": "validation_error", "detail": "Supply a request_key of 1–128 characters"}
            )
        if self.context.get("update") and not isinstance(data.get("expected_version"), int):
            raise ValidationError(
                {
                    "code": "validation_error",
                    "detail": "Supply expected_version for a trigger update",
                }
            )
        return dict(data)


class ExperimentEventInputSerializer(serializers.Serializer):
    event_name = serializers.CharField(max_length=100)
    occurred_at = serializers.DateTimeField()
    bindings = serializers.JSONField(default=dict)
    request_key = serializers.CharField(max_length=100)

    def to_internal_value(self, data):
        if not isinstance(data, dict) or set(data) - set(self.fields):
            raise ValidationError({"detail": "Unsupported event fields"})
        super().to_internal_value(data)
        return dict(data)


class ExperimentEventReceiptSerializer(serializers.Serializer):
    event_id = serializers.UUIDField()
    state = serializers.CharField()
    received_at = serializers.DateTimeField()
    inspect = serializers.CharField()


class ExperimentFireQuerySerializer(serializers.Serializer):
    evidence_fire = serializers.UUIDField(required=False)
    evidence_cursor = serializers.IntegerField(min_value=0, default=0)
    trigger = serializers.UUIDField(required=False)
    state = serializers.ChoiceField(
        choices=["pending", "admitted", "completed", "failed", "suppressed", "revoked"],
        required=False,
    )
    cursor = serializers.UUIDField(required=False)
    limit = serializers.IntegerField(min_value=1, max_value=100, default=100)


class ExperimentFireSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    trigger = serializers.UUIDField()
    trigger_version = serializers.IntegerField()
    event = serializers.UUIDField(allow_null=True)
    state = serializers.CharField()
    reason_code = serializers.CharField(allow_blank=True)
    assignment = serializers.UUIDField(allow_null=True)
    evidence = serializers.JSONField()
    received_at = serializers.DateTimeField()
    next_attempt_at = serializers.DateTimeField()
    admitted_at = serializers.DateTimeField(allow_null=True)
    settled_at = serializers.DateTimeField(allow_null=True)


class ExperimentTriggerSerializer(serializers.ModelSerializer):
    # Renders the service's snapshot (a dict), which a keyed retry replays unchanged.
    capability = serializers.UUIDField(read_only=True, allow_null=True)
    capability_name = serializers.SerializerMethodField()

    def get_capability_name(self, trigger) -> str | None:
        return self.context["capability_names"].get(trigger["capability"])

    class Meta:
        model = ResearchExperimentTrigger
        fields = [
            "id",
            "version",
            "target",
            "configuration",
            "disabled_at",
            "kind",
            "instruction",
            "every_hours",
            "capability",
            "capability_name",
            "threshold",
            "max_sends",
            "max_spend_credits",
            "sends",
            "enabled",
            "next_at",
            "last_sent_at",
            "note",
            "created_at",
        ]
        read_only_fields = fields


def capability_names(experiment, triggers):
    identifiers = {trigger["capability"] for trigger in triggers if trigger["capability"]}
    names = Capability.objects.filter(project_id=experiment.project_id, pk__in=identifiers)
    return {"capability_names": {str(pk): name for pk, name in names.values_list("pk", "name")}}


class ExperimentAutomationSerializer(serializers.Serializer):
    triggers = ExperimentTriggerSerializer(many=True)
    fires = ExperimentFireSerializer(many=True)
    next_cursor = serializers.UUIDField(allow_null=True)
    evidence_page = serializers.JSONField(required=False)
    metrics = serializers.JSONField(required=False)


class ExperimentListSerializer(serializers.ModelSerializer):
    state = serializers.SerializerMethodField()
    runs = serializers.SerializerMethodField()

    last_run_at = serializers.SerializerMethodField()
    datasets = serializers.SerializerMethodField()
    models = serializers.SerializerMethodField()

    def get_datasets(self, obj) -> list[str]:
        return research_experiments.table_references(obj)["datasets"]

    def get_models(self, obj) -> list[str]:
        return research_experiments.table_references(obj)["models"]

    def latest_run(self, obj):
        return max(
            (
                run
                for revision in obj.revisions.all()
                for run in revision.runs.all()
                if not run.specification.get("task", {}).get("controller_assignment")
            ),
            key=lambda run: run.created_at,
            default=None,
        )

    def get_state(self, obj) -> str:
        run = self.latest_run(obj)
        return run.state if run else "draft"

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_last_run_at(self, obj):
        run = self.latest_run(obj)
        return run.created_at if run else None

    def get_runs(self, obj) -> int:
        return sum(len(r.runs.all()) for r in obj.revisions.all())

    class Meta:
        model = ResearchExperiment
        fields = [
            "id",
            "project",
            "name",
            "objective",
            "version",
            "state",
            "runs",
            "created_at",
            "updated_at",
            "last_run_at",
            "datasets",
            "models",
        ]
        read_only_fields = fields


class ExperimentDetailSerializer(ExperimentListSerializer):
    record = serializers.SerializerMethodField()
    messages = serializers.SerializerMethodField()

    @extend_schema_field(WorkshopMessageSerializer(many=True))
    def get_messages(self, obj):
        return experiment_conversation.conversation(obj)

    def get_record(self, obj) -> dict:
        return research_experiments.describe(obj)

    class Meta(ExperimentListSerializer.Meta):
        fields = [*ExperimentListSerializer.Meta.fields, "record", "messages"]
        read_only_fields = fields


class ExperimentRenameSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)


class ResearchExperimentViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    serializer_class = ExperimentDetailSerializer
    filterset_fields = ["project"]
    search_fields = ["name", "objective"]
    ordering_fields = ["created_at", "updated_at", "name"]

    def get_serializer_class(self):
        return ExperimentListSerializer if self.action == "list" else self.serializer_class

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ResearchExperiment.objects.none()
        return (
            ResearchExperiment.objects.filter(
                deleted_at__isnull=True,
                project_id__in=project_ids_for(self.request.user, self.request.auth),
            )
            .select_related("project")
            .prefetch_related("revisions__runs")
            .order_by("-updated_at")
        )

    @extend_schema(request=ExperimentRenameSerializer, responses=ExperimentListSerializer)
    def partial_update(self, request, pk=None):
        experiment = self.get_object()
        serializer = ExperimentRenameSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        experiment.name = serializer.validated_data["name"]
        experiment.save(update_fields=["name", "updated_at"])
        return Response(ExperimentListSerializer(experiment).data)

    @extend_schema(
        parameters=[ExperimentActivityQuerySerializer], responses=ExperimentActivitySerializer
    )
    @action(detail=True, methods=["get"])
    def activity(self, request, pk=None):
        query = ExperimentActivityQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(
            ExperimentActivitySerializer(
                experiment_operator.activity(self.get_object(), **query.validated_data)
            ).data
        )

    @extend_schema(responses={204: None})
    def destroy(self, request, pk=None):
        research_experiments.delete(self.get_object())
        return Response(status=204)

    @extend_schema(
        parameters=[ExperimentRetainedSourceQuerySerializer], responses=ExperimentCodeSerializer
    )
    @action(detail=True, methods=["get"])
    def source(self, request, pk=None):
        query = ExperimentRetainedSourceQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        try:
            source = experiment_source.inspect(self.get_object(), **query.validated_data)
        except (InputValidationError, DatasetError) as exc:
            raise ValidationError(exc.detail) from exc
        return Response(ExperimentCodeSerializer(source).data)

    @extend_schema(request=ExperimentCodeInputSerializer, responses=ExperimentCodeSerializer)
    @action(detail=True, methods=["post"], url_path="save-source")
    def save_source(self, request, pk=None):
        body = ExperimentCodeInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            source = experiment_source.save(self.get_object(), request.user, **body.validated_data)
        except (InputValidationError, DatasetError) as exc:
            raise ValidationError(exc.detail) from exc
        return Response(ExperimentCodeSerializer(source).data)

    @extend_schema(
        methods=["get"],
        parameters=[ExperimentPreviewQuerySerializer],
        responses=ExperimentPreviewSerializer(many=True),
    )
    @extend_schema(
        methods=["post"],
        request=ExperimentPreviewInputSerializer,
        responses=ExperimentPreviewSerializer,
    )
    @action(detail=True, methods=["get", "post"], pagination_class=None)
    def previews(self, request, pk=None):
        experiment = self.get_object()
        if request.method == "GET":
            query = ExperimentPreviewQuerySerializer(data=request.query_params)
            query.is_valid(raise_exception=True)
            return Response(
                ExperimentPreviewSerializer(
                    experiment_source.previews(experiment, **query.validated_data), many=True
                ).data
            )
        body = ExperimentPreviewInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            run = experiment_source.preview(experiment, request.user, **body.validated_data)
        except (InputValidationError, DatasetError) as exc:
            raise ValidationError(exc.detail) from exc
        return Response(ExperimentPreviewSerializer(run).data)

    @extend_schema(methods=["get"], responses={(200, "text/event-stream"): OpenApiTypes.BINARY})
    @extend_schema(
        methods=["post"],
        request=ExperimentEventInputSerializer,
        responses={202: ExperimentEventReceiptSerializer},
    )
    @action(detail=True, methods=["get", "post"])
    def events(self, request, pk=None):
        """The experiment's chat as it changes, and a value that changes with its runs."""
        experiment = self.get_object()
        if request.method == "POST":
            body = ExperimentEventInputSerializer(data=request.data)
            body.is_valid(raise_exception=True)
            try:
                receipt = research_triggers.receive(experiment, request.user, body.validated_data)
            except InputValidationError as exc:
                raise ValidationError(
                    {"code": getattr(exc, "code", "validation_error"), "detail": exc.detail}
                ) from exc
            return Response(ExperimentEventReceiptSerializer(receipt).data, status=202)
        user, auth = request.user, request.auth

        def read(seen):
            # Asked several times a second: the chat is rebuilt only when something it
            # reads from the experiment's own runs changed, or to catch what it reads
            # from elsewhere (a training job, a delegated task).
            try:
                if not ResearchExperiment.objects.filter(
                    pk=experiment.pk, project_id__in=project_ids_for(user, auth)
                ).exists():
                    return None
                record, chat = experiment_conversation.revision(experiment)
                now = time.monotonic()
                if chat == seen["chat"] and now - seen["built"] < 2:
                    return {}
                payload = {
                    "messages": WorkshopMessageSerializer(
                        experiment_conversation.conversation(experiment), many=True
                    ).data,
                    "record": record,
                }
                sent = experiment_conversation.digest(payload)
                changed = sent != seen["sent"]
                seen.update(chat=chat, built=now, sent=sent)
                return payload if changed else {}
            finally:
                connections.close_all()

        async def stream():
            seen = {"chat": None, "built": 0.0, "sent": None}
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                value = await sync_to_async(read)(seen)
                if value is None:
                    return
                if value:
                    yield f"data: {json.dumps(value, cls=DjangoJSONEncoder)}\n\n"
                else:
                    yield ": keepalive\n\n"
                await asyncio.sleep(0.3)

        response = StreamingHttpResponse(stream(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response

    @extend_schema(request=ExperimentCreateSerializer, responses={201: ExperimentDetailSerializer})
    def create(self, request):
        body = ExperimentCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        args = dict(body.validated_data)
        document = args.pop("document", None)
        project = get_object_or_404(
            Project, pk=args.pop("project"), pk__in=project_ids_for(request.user, request.auth)
        )

        def create():
            with transaction.atomic():
                experiment = research_experiments.create(
                    project, request.user, **args, document=document
                )
                if document is not None:
                    research_experiments.revise(
                        experiment,
                        expected_version=1,
                        document=document,
                        request_key=f"definition:{args['request_key']}",
                    )
                    experiment.refresh_from_db()
                else:
                    run = experiment_conversation.send(
                        experiment,
                        request.user,
                        text=experiment.objective,
                        request_key=args["request_key"],
                    )
                    experiment_conversation.wake(run)
            return experiment

        return self.changed(create, status=201)

    def changed(self, operation, *, status=200):
        try:
            obj = operation()
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from exc
        return Response(ExperimentDetailSerializer(obj).data, status=status)

    @extend_schema(request=ExperimentMessageInputSerializer, responses=ExperimentDetailSerializer)
    @action(detail=True, methods=["post"])
    def messages(self, request, pk=None):
        body = ExperimentMessageInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        experiment = self.get_object()

        def send():
            with transaction.atomic():
                run = experiment_conversation.send(experiment, request.user, **body.validated_data)
                experiment_conversation.wake(run)
            return self.get_queryset().get(pk=experiment.pk)

        return self.changed(send)

    @extend_schema(responses=IntegrationPartnerSerializer(many=True))
    @action(detail=True, methods=["get"], url_path="integration-events", pagination_class=None)
    def integration_events(self, request, pk=None):
        self.get_object()
        return Response(
            IntegrationPartnerSerializer(integration_triggers.catalogue(), many=True).data
        )

    @extend_schema(request=IntegrationRuleSerializer, responses=IntegrationPreviewSerializer)
    @action(detail=True, methods=["post"], url_path="integration-preview")
    def integration_preview(self, request, pk=None):
        self.get_object()
        body = IntegrationRuleSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            rule = integration_triggers.IntegrationRule.model_validate(body.validated_data)
            result = integration_triggers.preview(rule)
        except ContractError as exc:
            raise ValidationError({"detail": "Choose valid integration event conditions"}) from exc
        except RuntimeError as exc:
            raise ValidationError(
                {"detail": "OpenRouter catalogue unavailable. Try again."}
            ) from exc
        return Response(IntegrationPreviewSerializer(result).data)

    @extend_schema(methods=["get"], responses=ExperimentTriggerSerializer(many=True))
    @extend_schema(
        methods=["post"],
        request=ExperimentTriggerInputSerializer,
        responses={201: ExperimentTriggerSerializer},
    )
    @action(detail=True, methods=["get", "post"], pagination_class=None)
    def triggers(self, request, pk=None):
        experiment = self.get_object()
        if request.method == "GET":
            rows = [
                research_triggers.snapshot(row)
                for row in experiment.triggers.order_by("created_at")
            ]
            return Response(
                ExperimentTriggerSerializer(
                    rows, many=True, context=capability_names(experiment, rows)
                ).data
            )
        body = ExperimentTriggerInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            trigger = research_triggers.create(experiment, request.user, **body.validated_data)
        except InputValidationError as exc:
            raise ValidationError(
                {"code": getattr(exc, "code", "validation_error"), "detail": exc.detail}
            ) from exc
        return Response(
            ExperimentTriggerSerializer(
                trigger, context=capability_names(experiment, [trigger])
            ).data,
            status=201,
        )

    @extend_schema(methods=["delete"], responses={204: None})
    @extend_schema(
        methods=["patch"],
        request=ExperimentTriggerInputSerializer,
        responses=ExperimentTriggerSerializer,
    )
    @action(
        detail=True, methods=["delete", "patch"], url_path=r"triggers/(?P<trigger>[0-9a-f-]{36})"
    )
    def trigger(self, request, pk=None, trigger=None):
        experiment = self.get_object()
        try:
            if request.method == "DELETE":
                research_triggers.remove(experiment, request.user, trigger)
                return Response(status=204)
            body = ExperimentTriggerInputSerializer(data=request.data, context={"update": True})
            body.is_valid(raise_exception=True)
            result = research_triggers.update(
                experiment, request.user, trigger, **body.validated_data
            )
        except InputValidationError as exc:
            raise ValidationError(
                {"code": getattr(exc, "code", "validation_error"), "detail": exc.detail}
            ) from exc
        return Response(
            ExperimentTriggerSerializer(result, context=capability_names(experiment, [result])).data
        )

    @extend_schema(
        parameters=[ExperimentFireQuerySerializer], responses=ExperimentAutomationSerializer
    )
    @action(detail=True, methods=["get"], url_path="trigger-fires")
    def trigger_fires(self, request, pk=None):
        query = ExperimentFireQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        experiment = self.get_object()
        try:
            result = research_triggers.inspect(experiment, **query.validated_data)
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from exc
        return Response(
            ExperimentAutomationSerializer(
                result, context=capability_names(experiment, result.get("triggers", []))
            ).data
        )

    @extend_schema(request=WorkshopMessageControlSerializer, responses=ExperimentDetailSerializer)
    @action(detail=True, methods=["post"], url_path="messages/control")
    def messages_control(self, request, pk=None):
        body = WorkshopMessageControlSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        experiment = self.get_object()

        def change():
            experiment_conversation.control(experiment, **body.validated_data)
            return self.get_queryset().get(pk=experiment.pk)

        return self.changed(change)

    @extend_schema(request=ExperimentRevisionInputSerializer, responses=ExperimentDetailSerializer)
    @action(detail=True, methods=["post"])
    def revise(self, request, pk=None):
        body = ExperimentRevisionInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        experiment = self.get_object()

        def save():
            research_experiments.revise(experiment, **body.validated_data)
            return self.get_queryset().get(pk=experiment.pk)

        return self.changed(save)

    @extend_schema(request=ExperimentPlanInputSerializer, responses=ExperimentPlanSerializer)
    @action(detail=True, methods=["post"])
    def plan(self, request, pk=None):
        body = ExperimentPlanInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            plan = experiment_plans.resolve(self.get_object(), **body.validated_data)
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from exc
        return Response(ExperimentPlanSerializer(plan).data)

    @extend_schema(request=ExperimentRunInputSerializer, responses=ExperimentDetailSerializer)
    @action(detail=True, methods=["post"])
    def run(self, request, pk=None):
        body = ExperimentRunInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        experiment = self.get_object()

        def launch():
            with transaction.atomic():
                run = experiment_engine.start(experiment, request.user, **body.validated_data)
                transaction.on_commit(lambda: advance_flow.delay(str(run.pk)), robust=True)
            return self.get_queryset().get(pk=experiment.pk)

        return self.changed(launch)

    @extend_schema(request=ExperimentStopInputSerializer, responses=ExperimentDetailSerializer)
    @action(detail=True, methods=["post"])
    def stop(self, request, pk=None):
        body = ExperimentStopInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        experiment = self.get_object()
        run = get_object_or_404(
            ResearchAssignment,
            pk=body.validated_data["run"],
            experiment_revision__experiment=experiment,
        )
        research.stop(run)
        return Response(ExperimentDetailSerializer(self.get_queryset().get(pk=experiment.pk)).data)

    @extend_schema(request=ExperimentRetryInputSerializer, responses=ExperimentDetailSerializer)
    @action(detail=True, methods=["post"])
    def retry(self, request, pk=None):
        body = ExperimentRetryInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        experiment = self.get_object()
        run = get_object_or_404(
            ResearchAssignment,
            pk=body.validated_data["run"],
            experiment_revision__experiment=experiment,
            execution__isnull=False,
        )

        def launch():
            with transaction.atomic():
                experiment_engine.retry(run, request_key=body.validated_data["request_key"])
                transaction.on_commit(lambda: advance_flow.delay(str(run.pk)), robust=True)
            return self.get_queryset().get(pk=experiment.pk)

        return self.changed(launch)

    @extend_schema(
        parameters=[ExperimentSourceQuerySerializer],
        responses=ExperimentSourceSerializer(many=True),
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def sources(self, request):
        query = ExperimentSourceQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        project = get_object_or_404(
            Project,
            pk=query.validated_data["project"],
            pk__in=project_ids_for(request.user, request.auth),
        )
        return Response(
            ExperimentSourceSerializer(research_experiments.sources(project), many=True).data
        )
