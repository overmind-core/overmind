from typing import Literal
from uuid import UUID

from asgiref.sync import sync_to_async
from django.db.models import Q
from django.utils import timezone
from pydantic import Field, model_validator

from overbae.core.errors import InputValidationError, SourceReadError
from overbae.models import AgentChat, AgentObjective, AgentSubscription, AgentTask, ManagedAgent
from overbae.services import managed_agents, platform_operations
from overbae.services.agents import (
    decisions,
    objectives,
    plans,
    reconciliation,
    tasks,
    triggers,
)
from overbae.services.agents.contracts import ObjectiveSummary, TaskLimits
from overbae.services.mcp.contracts.common import MCPModel
from overbae.services.mcp.errors import MCPError
from overbae.services.platform_operations.contracts import Caller


class InstallProjectSpecialists(MCPModel):
    pass


class ProjectSpecialistsReceipt(MCPModel):
    agents: list[dict]


def install_specialists(payload, context):
    return ProjectSpecialistsReceipt(
        agents=[
            managed_agents.describe(a) for a in managed_agents.install_specialists(context.project)
        ]
    )


class SaveAgentSetup(MCPModel):
    operation: Literal["create"] = "create"
    name: str = Field(min_length=1, max_length=255)
    icon: str = Field(default="agent", max_length=90000)
    goal: str = Field(min_length=1, max_length=15000)
    request_key: str = Field(min_length=1, max_length=128)


class SubmitAgentTask(MCPModel):
    limits: TaskLimits | None = None
    agent: UUID
    text: str = Field(min_length=1, max_length=15000)
    request_key: str = Field(min_length=1, max_length=128)


class ConfigureAgent(MCPModel):
    agent: UUID
    enabled: bool | None = None
    goal: str | None = Field(default=None, min_length=1, max_length=15000)
    name: str | None = Field(default=None, min_length=1, max_length=255)
    icon: str | None = Field(default=None, min_length=1, max_length=90000)


class InspectAgentSetup(MCPModel):
    agent: UUID


class AgentSetupReceipt(MCPModel):
    agent: dict
    submitted_task: UUID | None = None


def invoke(payload, context):
    submitted_task = None
    try:
        if isinstance(payload, SaveAgentSetup):
            agent = managed_agents.create(
                context.project,
                context.user,
                **payload.model_dump(exclude={"operation"}),
            )
        else:
            agent = (
                ManagedAgent.objects.filter(project=context.project, pk=payload.agent)
                .select_related("project")
                .first()
            )
            if agent is None:
                raise MCPError("agent_not_found", "Select an agent in this project")
            if isinstance(payload, ConfigureAgent):
                agent = managed_agents.configure(
                    agent, context.user, **payload.model_dump(exclude={"agent"}, exclude_none=True)
                )
            elif isinstance(payload, SubmitAgentTask):
                submitted_task = tasks.submit(
                    agent,
                    context.user,
                    text=payload.text,
                    request_key=payload.request_key,
                    limits=payload.limits.model_dump(mode="json", exclude_none=True)
                    if payload.limits
                    else None,
                )
        return AgentSetupReceipt(
            submitted_task=submitted_task.pk if submitted_task else None,
            agent=managed_agents.describe(agent)
            | {
                "tasks": [
                    tasks.describe_task(row)
                    for row in AgentTask.objects.filter(agent=agent)
                    .select_related("agent")
                    .order_by("-created_at")[:20]
                ]
            },
        )
    except InputValidationError as exc:
        raise MCPError("invalid_agent_setup", str(exc.detail)) from exc


class OvermindChat(MCPModel):
    operation: Literal["create", "message", "inspect", "cancel"]
    deliverable: Literal["answer", "proposal"] | None = Field(
        default=None,
        description="Message only. Choose proposal to return pinned plans without dispatching them. Follow-ups retain the active task's deliverable.",
    )
    chat: UUID | None = None
    task: UUID | None = None
    text: str = Field(default="", max_length=15000)
    request_key: str = Field(default="", max_length=128)


class ChatReceipt(MCPModel):
    chat: dict


def chat_invoke(payload, context):
    try:
        if payload.operation != "message" and payload.deliverable is not None:
            raise InputValidationError("Only messages accept a deliverable")
        if payload.operation == "create":
            if not payload.request_key:
                raise InputValidationError("Supply a request key")
            chat = tasks.create_chat(context.project, context.user, payload.request_key)
        else:
            chat = AgentChat.objects.filter(
                pk=payload.chat, project=context.project, created_by=context.user
            ).first()
            if chat is None:
                raise MCPError("chat_not_found", "Select a chat in this project")
            if payload.operation == "message":
                if not payload.request_key:
                    raise InputValidationError("Supply a request key")
                tasks.send(
                    chat,
                    text=payload.text,
                    request_key=payload.request_key,
                    task_id=payload.task,
                    deliverable=payload.deliverable,
                )
            elif payload.operation == "cancel":
                tasks.cancel(chat, payload.task)
        return ChatReceipt(chat=tasks.describe(chat))
    except InputValidationError as error:
        raise MCPError("invalid_chat_request", str(error.detail)) from error


class ProjectOperation(MCPModel):
    operation: str = Field(default="", max_length=64)
    parameters: dict = Field(default_factory=dict)


class OperationReceipt(MCPModel):
    result: dict


def project_operation(payload, context):
    caller = Caller(context.project, timezone.now())
    if not payload.operation:
        return OperationReceipt(result={"operations": platform_operations.descriptions(caller)})
    try:
        return OperationReceipt(
            result=platform_operations.execute(payload.operation, caller, payload.parameters)
        )
    except SourceReadError as error:
        raise MCPError("source_read_failed", error.detail, retryable=error.retryable) from error
    except InputValidationError as error:
        raise MCPError("invalid_operation", str(error.detail)) from error


class OvermindTask(MCPModel):
    sources: list[str] = Field(
        default_factory=list,
        max_length=200,
        description="Exact typed source references for a new objective: project records, trace:<trace_id>, observed_span:<trace_id>/<span_id>, or accessible action:<UUID> receipts. Bindings use the source's native reader and grant no additional access.",
    )
    prior_protocol: str | None = Field(
        default=None,
        pattern="^[0-9a-f]{64}$",
        description="Optional immutable comparison protocol fingerprint when requesting a historical verdict.",
    )
    limits: TaskLimits | None = None
    operations: list[str] | None = Field(
        default=None,
        max_length=100,
        description="Optional operation grant at admission. Delegated tasks inherit its restrictions.",
    )
    deliverable: Literal[
        "answer", "proposal", "launch", "execution", "artifact", "product_verdict"
    ] = "answer"
    plan_cursor: int | None = Field(
        default=None,
        ge=0,
        description="For inspect, include plan revisions after this event cursor. Start at zero.",
    )
    retry_model: bool = False
    operation: Literal[
        "submit", "inspect", "cancel", "recover", "reconcile", "pause", "resume", "take_ownership"
    ]
    task: UUID | None = None
    objective_id: UUID | None = None
    expected_authority_revision: int | None = Field(default=None, ge=1)
    text: str = Field(default="", max_length=15000)
    request_key: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def selectors(self):
        if self.operation == "submit":
            if self.task is not None:
                raise ValueError("Submit accepts an optional objective, not a task selector")
        elif self.operation in {"inspect", "cancel"}:
            if (self.task is None) == (self.objective_id is None):
                raise ValueError("Select exactly one task or objective")
        elif self.operation in {"recover", "reconcile"}:
            if self.task is None or self.objective_id is not None:
                raise ValueError("Recovery and reconciliation require a task selector")
        elif self.objective_id is None or self.task is not None:
            raise ValueError("Objective controls require an objective selector")
        if (
            self.objective_id
            and self.operation in {"cancel", "pause", "resume", "take_ownership"}
            and (not self.request_key or self.expected_authority_revision is None)
        ):
            raise ValueError("Objective controls require a request key and authority revision")
        return self


class TaskReceipt(MCPModel):
    plan: dict = Field(default_factory=dict)
    plan_history: dict | None = None
    task: dict | None = None
    objective: ObjectiveSummary | None = None
    control_event: int | None = None
    admitted_task: UUID | None = None
    children: list[dict] = Field(default_factory=list)


def task_invoke(payload, context):
    if payload.objective_id:
        objective = AgentObjective.objects.filter(
            project=context.project, pk=payload.objective_id
        ).first()
        if objective is None:
            raise MCPError("objective_not_found", "Select an objective in this project")
        if payload.operation in {"cancel", "pause", "resume", "take_ownership"}:
            try:
                receipt = objectives.control(
                    context.project,
                    context.user,
                    objective.pk,
                    payload.operation,
                    payload.expected_authority_revision,
                    payload.request_key,
                )
                return TaskReceipt(
                    objective=receipt["objective"],
                    control_event=receipt["event"],
                    admitted_task=receipt["task"],
                )
            except InputValidationError as error:
                raise MCPError("invalid_objective_control", str(error.detail)) from error
        if payload.operation == "inspect":
            return task_receipt(
                objective.active_episode or objective.origin_task, payload.plan_cursor
            )
    if payload.operation == "submit":
        try:
            task = tasks.submit_request(
                context.project,
                context.user,
                text=payload.text,
                request_key=payload.request_key,
                prior_protocol=payload.prior_protocol,
                objective_id=payload.objective_id,
                sources=payload.sources,
                deliverable=payload.deliverable,
                operations=payload.operations,
                limits=payload.limits.model_dump(mode="json", exclude_none=True)
                if payload.limits
                else None,
            )
            if task is None:
                objective.refresh_from_db()
                return TaskReceipt(objective=objectives.describe(objective))
            return task_receipt(task)
        except SourceReadError as error:
            raise MCPError("source_read_failed", error.detail, retryable=error.retryable) from error
        except InputValidationError as error:
            raise MCPError("invalid_task_request", str(error.detail)) from error
    task = (
        AgentTask.objects.select_related("agent")
        .filter(pk=payload.task, project=context.project)
        .first()
    )
    if task is None:
        raise MCPError("task_not_found", "Select a task in this project")
    try:
        if payload.operation != "inspect":
            decisions.authorize(task, context.user)
        if payload.operation == "cancel":
            tasks.stop_task(task, actor=context.user)
        elif payload.operation == "reconcile":
            reconciliation.inspect(task)
        elif payload.operation == "recover":
            reconciliation.inspect(task)
            tasks.recover(task, retry_model=payload.retry_model)
        task.refresh_from_db()
        return task_receipt(task, payload.plan_cursor)
    except InputValidationError as error:
        raise MCPError("invalid_task_request", str(error.detail)) from error


def task_receipt(task, cursor=None):
    return TaskReceipt(
        objective=objectives.describe(task.objective_record),
        plan={"objective": str(task.objective_record_id), **plans.latest(task)},
        plan_history=plans.page(task, cursor, 10) if cursor is not None else None,
        task=tasks.describe_task(task),
        children=[
            tasks.describe_task(child)
            for child in task.children.select_related("agent").order_by("created_at")
        ],
    )


class AgentTriggerInput(MCPModel):
    deliverable: Literal[
        "answer", "proposal", "launch", "execution", "artifact", "product_verdict"
    ] = "answer"
    operation: Literal["create", "inspect", "configure", "receive", "take_ownership", "occurrences"]
    cursor: UUID | None = None
    page_size: int = Field(default=50, ge=1, le=100)
    trigger: UUID | None = None
    agent: UUID | None = None
    name: str = Field(default="", max_length=255)
    source: Literal["signal", "schedule", "webhook"] = "signal"
    objective: str = Field(default="", max_length=15000)
    objective_id: UUID | None = None
    expected_authority_revision: int | None = Field(default=None, ge=1)
    filters: dict[str, str] = Field(default_factory=dict, max_length=3)
    operations: list[str] | None = Field(
        default=None,
        max_length=100,
        description="Optional operation grant inherited by each wake and its delegates.",
    )
    limits: TaskLimits | None = None
    every_seconds: int | None = Field(default=None, ge=60, le=31536000)
    approved_plans: list[str] = Field(default_factory=list, max_length=20)
    enabled: bool = True
    source_id: str = Field(default="", max_length=255)
    payload: dict = Field(default_factory=dict)
    request_key: str = Field(default="", max_length=128)


class AgentTriggerReceipt(MCPModel):
    triggers: list[dict]
    occurrence: dict | None = None
    occurrences: list[dict] = Field(default_factory=list)
    next_cursor: UUID | None = None


def trigger_invoke(payload, context):
    try:
        rows = AgentSubscription.objects.select_related("owner_membership__user").filter(
            project=context.project
        )
        if payload.operation == "inspect":
            if payload.agent:
                rows = rows.filter(agent_id=payload.agent)
            if payload.cursor:
                rows = rows.filter(pk__gt=payload.cursor)
            page = list(rows.order_by("pk")[: payload.page_size + 1])
            return AgentTriggerReceipt(
                triggers=[triggers.describe(row) for row in page[: payload.page_size]],
                next_cursor=page[payload.page_size - 1].pk
                if len(page) > payload.page_size
                else None,
            )
        if payload.operation == "create":
            if not payload.request_key:
                raise InputValidationError("Supply a trigger request key")
            agent = (
                ManagedAgent.objects.filter(project=context.project, pk=payload.agent).first()
                if payload.agent
                else None
            )
            if payload.agent and agent is None:
                raise InputValidationError("Choose a bot in this project")
            row = triggers.create(
                context.project,
                context.user,
                agent=agent,
                **payload.model_dump(
                    mode="json",
                    exclude_none=True,
                    exclude={
                        "operation",
                        "trigger",
                        "agent",
                        "enabled",
                        "source_id",
                        "payload",
                        "cursor",
                        "page_size",
                        "expected_authority_revision",
                    },
                ),
            )
        else:
            row = rows.filter(pk=payload.trigger).first()
            if row is None:
                raise InputValidationError("Choose a trigger in this project")
            if payload.operation == "occurrences":
                events = row.occurrences.select_related("task")
                if payload.cursor:
                    anchor = events.filter(pk=payload.cursor).first()
                    if anchor is None:
                        raise InputValidationError("Choose an occurrence from this trigger")
                    events = events.filter(
                        Q(created_at__lt=anchor.created_at)
                        | Q(created_at=anchor.created_at, pk__lt=anchor.pk)
                    )
                page = list(events.order_by("-created_at", "-pk")[: payload.page_size + 1])
                return AgentTriggerReceipt(
                    triggers=[triggers.describe(row)],
                    occurrences=[
                        {
                            "id": str(event.pk),
                            "source_id": event.source_id,
                            "state": event.state,
                            "task": str(event.task_id) if event.task_id else None,
                            "task_state": event.task.state if event.task_id else None,
                            "created_at": event.created_at.isoformat(),
                        }
                        for event in page[: payload.page_size]
                    ],
                    next_cursor=page[payload.page_size - 1].pk
                    if len(page) > payload.page_size
                    else None,
                )
            if payload.operation == "take_ownership":
                triggers.take_ownership(
                    row,
                    context.user,
                    request_key=payload.request_key,
                    expected_revision=payload.expected_authority_revision,
                )
            elif payload.operation == "configure":
                triggers.configure(
                    row,
                    context.user,
                    enabled=payload.enabled if "enabled" in payload.model_fields_set else None,
                    limits=payload.limits,
                )
            elif payload.operation == "receive":
                if row.source != "webhook":
                    raise InputValidationError("Only webhook triggers accept external events")
                occurrence = triggers.receive(row, payload.source_id, payload.payload)
                if occurrence:
                    occurrence = triggers.admit(occurrence.pk)
                return AgentTriggerReceipt(
                    triggers=[triggers.describe(row)],
                    occurrence={
                        "id": str(occurrence.pk) if occurrence else None,
                        "state": occurrence.state if occurrence else "unmatched",
                        "task": str(occurrence.task_id)
                        if occurrence and occurrence.task_id
                        else None,
                    },
                )
        return AgentTriggerReceipt(triggers=[triggers.describe(row)])
    except InputValidationError as error:
        raise MCPError("invalid_agent_trigger", str(error.detail)) from error


def register_managed_agent_tools(catalog):
    from overbae.services.mcp.catalog import ToolDefinition

    catalog.register(
        ToolDefinition(
            name="install_project_specialists",
            title="Install project specialists",
            description="Establish the project's Tracing, Data, Training and Benchmarking agents. Repeated calls return the same agents. Starts no tasks.",
            input_model=InstallProjectSpecialists,
            output_model=ProjectSpecialistsReceipt,
            read_only=False,
            idempotent=True,
            open_world=False,
            required_scopes=frozenset({"overmind:data:write"}),
            cost_class="free",
            async_mode="sync",
        ),
        sync_to_async(install_specialists, thread_sensitive=True),
    )
    catalog.register(
        ToolDefinition(
            name="read_project_operation",
            title="Read project operation",
            description="List project read operations or invoke one with its declared parameters.",
            input_model=ProjectOperation,
            output_model=OperationReceipt,
            read_only=True,
            idempotent=True,
            open_world=False,
            required_scopes=frozenset({"overmind:read"}),
            cost_class="free",
            async_mode="sync",
        ),
        sync_to_async(project_operation, thread_sensitive=True),
    )

    async def trigger_handler(payload, context):
        return await sync_to_async(trigger_invoke, thread_sensitive=True)(payload, context)

    catalog.register(
        ToolDefinition(
            name="agent_triggers",
            title="Agent triggers",
            description="Configure or inspect durable agent wakeups from signals, schedules and webhooks. Use stable webhook source IDs. Configure patches only supplied limits for future tasks. Set max_steps to null to remove the shared call cap.",
            input_model=AgentTriggerInput,
            output_model=AgentTriggerReceipt,
            read_only=False,
            idempotent=True,
            open_world=True,
            required_scopes=frozenset({"overmind:data:write"}),
            cost_class="compute",
            async_mode="sync",
        ),
        trigger_handler,
    )

    async def task_handler(payload, context):
        return await sync_to_async(task_invoke, thread_sensitive=True)(payload, context)

    catalog.register(
        ToolDefinition(
            name="overmind_task",
            title="Overmind task",
            description="Submit a headless request to Overmind with text and a request key. Inspect a task, its shared goal plan and its children (use plan_cursor for revisions), or cancel or recover it. Bots execute authorized operations directly and return unmet prerequisites in their receipts.",
            input_model=OvermindTask,
            output_model=TaskReceipt,
            read_only=False,
            idempotent=True,
            open_world=True,
            required_scopes=frozenset({"overmind:data:write"}),
            cost_class="compute",
            async_mode="sync",
        ),
        task_handler,
    )

    async def chat_handler(payload, context):
        return await sync_to_async(chat_invoke, thread_sensitive=True)(payload, context)

    catalog.register(
        ToolDefinition(
            name="overmind_chat",
            title="Overmind chat",
            description="Create, message or inspect an Overmind chat. Cancel a task.",
            input_model=OvermindChat,
            output_model=ChatReceipt,
            read_only=False,
            idempotent=True,
            open_world=True,
            required_scopes=frozenset({"overmind:data:write"}),
            cost_class="compute",
            async_mode="sync",
        ),
        chat_handler,
    )

    for name, model, read_only, description in (
        (
            "submit_agent_task",
            SubmitAgentTask,
            False,
            "Give a persistent bot a task under its defined role. Inspect its actions and receipts with overmind_task.",
        ),
        (
            "save_agent_setup",
            SaveAgentSetup,
            False,
            "Create a persistent agent with a name, icon and role instructions.",
        ),
        (
            "configure_agent",
            ConfigureAgent,
            False,
            "Update a bot's role, name, icon or enabled state. New tasks take the current role.",
        ),
        (
            "inspect_agent_setup",
            InspectAgentSetup,
            True,
            "Read the agent identity, role and recent tasks.",
        ),
    ):

        async def handler(payload, context):
            return await sync_to_async(invoke, thread_sensitive=True)(payload, context)

        catalog.register(
            ToolDefinition(
                name=name,
                title=name.replace("_", " ").capitalize(),
                description=description,
                input_model=model,
                output_model=AgentSetupReceipt,
                read_only=read_only,
                idempotent=True,
                open_world=name == "submit_agent_task",
                required_scopes=frozenset(
                    {"overmind:read" if read_only else "overmind:data:write"}
                ),
                cost_class="compute" if name == "submit_agent_task" else "free",
                async_mode="sync",
            ),
            handler,
        )
