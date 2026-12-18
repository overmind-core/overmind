from django.db.models import Case, Count, F, FloatField, Q, Sum, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import CursorPagination
from rest_framework.response import Response

from overbae.api.live_detail import LiveDetailMixin
from overbae.api.scoping import project_ids_for
from overbae.api.workshop_agent import ChatQuestionSerializer
from overbae.core.errors import InputValidationError
from overbae.models import AgentObjective, AgentTask
from overbae.services.agents import board, decisions, investigations, objectives, tasks


class AgentObjectiveSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    project = serializers.UUIDField()
    goal = serializers.CharField()
    state = serializers.ChoiceField(choices=AgentObjective.State.choices)
    outcome = serializers.ChoiceField(choices=AgentObjective.Outcome.choices, allow_null=True)
    authority_revision = serializers.IntegerField(min_value=1)
    plan_revision = serializers.IntegerField(min_value=0)
    origin_task = serializers.UUIDField(allow_null=True)
    active_episode = serializers.UUIDField(allow_null=True)
    created_at = serializers.DateTimeField()
    completed_at = serializers.DateTimeField(allow_null=True)


class AgentObjectiveControlSerializer(serializers.Serializer):
    objective_id = serializers.UUIDField()
    operation = serializers.ChoiceField(choices=["cancel", "pause", "resume", "take_ownership"])
    expected_authority_revision = serializers.IntegerField(min_value=1)
    request_key = serializers.CharField(max_length=128)


class AgentObjectiveControlReceiptSerializer(serializers.Serializer):
    objective = AgentObjectiveSerializer()
    event = serializers.IntegerField()
    task = serializers.UUIDField(allow_null=True)


class AgentDecisionRequestSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    kind = serializers.CharField()
    version = serializers.IntegerField()
    state = serializers.CharField()
    action = serializers.UUIDField()
    questions = ChatQuestionSerializer(many=True)
    answer = serializers.JSONField()


class AgentActivitySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    kind = serializers.CharField()
    payload = serializers.JSONField()
    created_at = serializers.DateTimeField()


class AgentActionSerializer(serializers.Serializer):
    span_id = serializers.CharField(required=False)
    id = serializers.UUIDField()
    operation = serializers.CharField()
    state = serializers.CharField()
    result = serializers.JSONField()
    created_at = serializers.DateTimeField()


class AgentTaskDetailSerializer(serializers.Serializer):
    model_call_limit = serializers.IntegerField(source="limits.max_steps", required=False)
    decision_state = serializers.CharField(required=False, allow_null=True)
    trace_id = serializers.CharField(required=False)
    id = serializers.UUIDField()
    project = serializers.UUIDField()
    parent = serializers.UUIDField(allow_null=True)
    agent = serializers.UUIDField(allow_null=True)
    name = serializers.CharField()
    objective = serializers.CharField()
    state = serializers.CharField()
    result = serializers.JSONField()
    created_at = serializers.DateTimeField()
    decisions = AgentDecisionRequestSerializer(many=True)
    activity = AgentActivitySerializer(many=True)
    actions = AgentActionSerializer(many=True)


class BoardPagination(CursorPagination):
    ordering = "-id"
    page_size = 75


class AgentBoardEntrySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    created_at = serializers.DateTimeField()
    run = serializers.UUIDField()
    title = serializers.CharField()
    run_state = serializers.CharField()
    task = serializers.UUIDField()
    agent = serializers.UUIDField(allow_null=True)
    name = serializers.CharField()
    icon = serializers.CharField()
    owner = serializers.CharField()
    owner_avatar = serializers.CharField()
    system_owned = serializers.BooleanField()
    kind = serializers.CharField()
    operation = serializers.CharField()
    state = serializers.CharField()
    message = serializers.CharField()


class AgentExecutionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    objective = serializers.CharField()
    name = serializers.CharField()
    state = serializers.CharField()
    created_at = serializers.DateTimeField()
    completed_at = serializers.DateTimeField(allow_null=True)
    decision_cost_usd = serializers.FloatField(allow_null=True)


class AgentDecisionResponseSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=4000, required=False, allow_blank=True)
    decision = serializers.UUIDField()
    version = serializers.IntegerField(min_value=1)
    request_key = serializers.CharField(max_length=128)
    answers = serializers.DictField(child=serializers.CharField(max_length=15000), required=False)
    approved = serializers.BooleanField(required=False)


class AgentRecoverySerializer(serializers.Serializer):
    retry_model = serializers.BooleanField(default=False)


class InvestigationFilters(serializers.Serializer):
    project = serializers.UUIDField()
    since = serializers.IntegerField(min_value=1000000000000, max_value=9999999999999)
    until = serializers.IntegerField(min_value=1000000000000, max_value=9999999999999)
    service = serializers.CharField(required=False)
    signal = serializers.CharField(required=False)
    page = serializers.IntegerField(required=False, min_value=1, max_value=2147483647)


class ActivityParticipantSerializer(serializers.Serializer):
    name = serializers.CharField()
    icon = serializers.CharField()
    state = serializers.CharField()
    actions = serializers.IntegerField()


class SignalInvestigationSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    run = serializers.UUIDField()
    state = serializers.CharField()
    source = serializers.CharField()
    occurred = serializers.IntegerField()
    signal = serializers.CharField()
    service = serializers.CharField()
    signal_id = serializers.CharField()
    trace = serializers.CharField()
    summary = serializers.CharField()
    participants = ActivityParticipantSerializer(many=True)


class InvestigationReportSerializer(serializers.Serializer):
    runs = serializers.IntegerField()
    days = serializers.DictField(child=serializers.IntegerField())
    more = serializers.BooleanField()
    items = SignalInvestigationSerializer(many=True)


class AgentTaskViewSet(LiveDetailMixin, viewsets.GenericViewSet):
    serializer_class = AgentTaskDetailSerializer
    filterset_fields = ["project", "state"]

    @extend_schema(parameters=[InvestigationFilters], responses=InvestigationReportSerializer)
    @action(detail=False, methods=["get"], filter_backends=[], pagination_class=None)
    def investigations(self, request):
        filters = InvestigationFilters(data=request.query_params)
        filters.is_valid(raise_exception=True)
        scope = filters.validated_data
        if scope["project"] not in project_ids_for(request.user, request.auth):
            result = {"runs": 0, "days": {}, "more": False, "items": []}
        else:
            result = investigations.signal_activity(**scope)
        return Response(InvestigationReportSerializer(result).data)

    @extend_schema(
        request=AgentObjectiveControlSerializer, responses=AgentObjectiveControlReceiptSerializer
    )
    @action(detail=False, methods=["post"], url_path="objective-control")
    def objective_control(self, request):
        body = AgentObjectiveControlSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        values = body.validated_data
        objective = get_object_or_404(
            AgentObjective.objects.select_related("project"),
            pk=values["objective_id"],
            project_id__in=project_ids_for(request.user, request.auth),
        )
        try:
            receipt = objectives.control(
                objective.project,
                request.user,
                objective.pk,
                values["operation"],
                values["expected_authority_revision"],
                values["request_key"],
            )
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(AgentObjectiveControlReceiptSerializer(receipt).data)

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return AgentTask.objects.none()
        queryset = (
            AgentTask.objects.filter(
                project_id__in=project_ids_for(self.request.user, self.request.auth)
            )
            .select_related("agent")
            .order_by("-created_at")
        )
        agent = self.request.query_params.get("agent")
        if agent:
            field = serializers.UUIDField()
            identifier = field.run_validation(agent)
            queryset = queryset.filter(
                Q(agent_id=identifier) | Q(event__payload__target_agent=str(identifier))
            )
        return queryset

    @extend_schema(parameters=[OpenApiParameter("agent", type=str)])
    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(
            AgentTaskDetailSerializer([tasks.describe_task(t) for t in page], many=True).data
        )

    @extend_schema(
        parameters=[
            OpenApiParameter("agent", type=str),
            OpenApiParameter(
                "order", type=str, enum=["date", "-date", "duration", "-duration", "cost", "-cost"]
            ),
        ],
        responses=AgentExecutionSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def executions(self, request):
        rows = self.filter_queryset(self.get_queryset())
        if agent := request.query_params.get("agent"):
            rows = rows.filter(agent_id=agent)
        if search := request.query_params.get("search", "").strip():
            matches = Q(objective__icontains=search) | Q(agent__name__icontains=search)
            if search.casefold() in "overmind":
                matches |= Q(agent_id__isnull=True)
            rows = rows.filter(matches)
        charge = Cast(KeyTextTransform("response_cost", "runs__usage"), FloatField())
        rows = rows.annotate(
            measured=Count(charge),
            attempted=Count("runs", filter=Q(runs__call_started_at__isnull=False)),
            decision_cost_usd=Case(
                When(measured=F("attempted"), then=Sum(charge)), output_field=FloatField()
            ),
            duration=F("completed_at") - F("created_at"),
        )
        order = request.query_params.get("order", "-date")
        column = {"date": "created_at", "duration": "duration", "cost": "decision_cost_usd"}.get(
            order.lstrip("-")
        )
        if not column:
            raise ValidationError("Unknown execution order")
        field = F(column)
        page = self.paginate_queryset(
            rows.order_by(
                field.desc(nulls_last=True)
                if order.startswith("-")
                else field.asc(nulls_last=True),
                "-id",
            )
        )
        for row in page:
            row.name = row.agent.name if row.agent_id else "Overmind"
        return self.get_paginated_response(AgentExecutionSerializer(page, many=True).data)

    @extend_schema(
        parameters=[OpenApiParameter("project", type=str, required=True)],
        responses=AgentBoardEntrySerializer(many=True),
    )
    @action(detail=False, methods=["get"], pagination_class=BoardPagination, filter_backends=[])
    def board(self, request):
        project = serializers.UUIDField().run_validation(request.query_params.get("project"))
        events = board.board_events(self.get_queryset().filter(project_id=project))
        page = self.paginate_queryset(events)
        entries = [board.board_entry(event) for event in page]
        return self.get_paginated_response(AgentBoardEntrySerializer(entries, many=True).data)

    def retrieve(self, request, pk=None):
        task = self.get_object()
        payload = tasks.describe_task(task)
        if task.parent_id is None:
            members = [
                tasks.describe_task(child)
                for child in task.descendants.select_related("agent").order_by("created_at", "pk")
            ]
            if members:
                payload["result"] = {
                    **payload["result"],
                    "participants": AgentTaskDetailSerializer(members, many=True).data,
                }
        return Response(AgentTaskDetailSerializer(payload).data)

    @extend_schema(request=AgentDecisionResponseSerializer, responses={410: None})
    @action(detail=True, methods=["post"])
    def responses(self, request, pk=None):
        self.get_object()
        return Response(status=410)

    @extend_schema(request=None, responses=AgentTaskDetailSerializer)
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        task = self.get_object()
        try:
            decisions.authorize(task, request.user)
            tasks.stop_task(task, actor=request.user)
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(AgentTaskDetailSerializer(tasks.describe_task(task)).data)

    @extend_schema(request=AgentRecoverySerializer, responses=AgentTaskDetailSerializer)
    @action(detail=True, methods=["post"])
    def recover(self, request, pk=None):
        body = AgentRecoverySerializer(data=request.data)
        body.is_valid(raise_exception=True)
        task = self.get_object()
        try:
            decisions.authorize(task, request.user)
            tasks.recover(task, **body.validated_data)
        except InputValidationError as error:
            raise ValidationError(error.detail) from error
        return Response(AgentTaskDetailSerializer(tasks.describe_task(task)).data)
