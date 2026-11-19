from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, extend_schema_field
from pydantic import ValidationError as ContractError
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from overbae.api.scoping import project_ids_for
from overbae.api.workshop_agent import WorkshopMessageControlSerializer, WorkshopMessageSerializer
from overbae.core.errors import InputValidationError
from overbae.models import Project, ResearchAssignment, ResearchExperiment
from overbae.services import (
    experiment_conversation,
    experiment_engine,
    research,
    research_experiments,
)
from overbae.services.research_contract import ResearchBudget
from overbae.tasks.research import advance, advance_flow


class ExperimentCreateSerializer(serializers.Serializer):
    project = serializers.UUIDField()
    name = serializers.CharField(max_length=255)
    objective = serializers.CharField(max_length=16000)
    cells = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=30)
    request_key = serializers.CharField(max_length=48)
    document = serializers.JSONField(required=False)


class ExperimentMessageInputSerializer(serializers.Serializer):
    question = serializers.UUIDField(required=False)
    text = serializers.CharField(max_length=8000)
    request_key = serializers.CharField(max_length=48)


class ExperimentRevisionInputSerializer(serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)
    document = serializers.JSONField()
    note = serializers.CharField(max_length=2000, default="", allow_blank=True)
    request_key = serializers.CharField(max_length=100)


def run_budget():
    return ResearchBudget().model_dump(mode="json")


class ExperimentRunInputSerializer(serializers.Serializer):
    revision = serializers.IntegerField(min_value=1)
    request_key = serializers.CharField(max_length=48)
    budget = serializers.JSONField(default=run_budget)
    instructions = serializers.CharField(max_length=8000, default="", allow_blank=True)
    parameters = serializers.DictField(default=dict)
    reuse_run = serializers.UUIDField(required=False)
    rerun_from = serializers.ListField(
        child=serializers.CharField(max_length=100), max_length=100, required=False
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


class ExperimentListSerializer(serializers.ModelSerializer):
    state = serializers.SerializerMethodField()
    runs = serializers.SerializerMethodField()

    def get_state(self, obj) -> str:
        runs = [
            run
            for revision in obj.revisions.all()
            for run in revision.runs.all()
            if not run.specification.get("task", {}).get("controller_assignment")
        ]
        return max(runs, key=lambda r: r.created_at).state if runs else "draft"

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
                project_id__in=project_ids_for(self.request.user, self.request.auth)
            )
            .select_related("project")
            .prefetch_related("revisions__runs")
            .order_by("-updated_at")
        )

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
                experiment = research_experiments.create(project, request.user, **args)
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
                    self.enqueue_agents(run)
            return experiment

        return self.changed(create, status=201)

    def changed(self, operation, *, status=200):
        try:
            obj = operation()
        except InputValidationError as exc:
            raise ValidationError(exc.detail) from exc
        return Response(ExperimentDetailSerializer(obj).data, status=status)

    @staticmethod
    def enqueue_agents(run):
        for owner in run.agents.filter(state__in=["ready", "waiting"]):
            transaction.on_commit(
                lambda identifier=str(owner.pk): advance.delay(identifier), robust=True
            )

    @extend_schema(request=ExperimentMessageInputSerializer, responses=ExperimentDetailSerializer)
    @action(detail=True, methods=["post"])
    def messages(self, request, pk=None):
        body = ExperimentMessageInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        experiment = self.get_object()

        def send():
            with transaction.atomic():
                run = experiment_conversation.send(experiment, request.user, **body.validated_data)
                self.enqueue_agents(run)
            return self.get_queryset().get(pk=experiment.pk)

        return self.changed(send)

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
