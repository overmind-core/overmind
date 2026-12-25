from uuid import UUID

from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field

from overbae.models import APIToken
from overbae.models.iam import delegation_denial
from overbae.services import activity
from overbae.services.billing_ledger import credit_report, project_credit_report
from overbae.services.billing_provider import get_billing
from overbae.services.mcp.context import accessible_projects
from overbae.services.mcp.contracts.activity import ReportOnboardingInput, ReportOnboardingOutput
from overbae.services.mcp.contracts.projects import (
    CreateApiKeyInput,
    CreateApiKeyOutput,
    CreditAttributionInput,
    CreditAttributionOutput,
    GetCreditBalanceInput,
    GetCreditBalanceOutput,
)
from overbae.services.mcp.errors import MCPError
from overbae.services.mcp.resources import interface_resource


class ListProjectsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=100)


class ProjectSummary(BaseModel):
    id: str
    name: str
    slug: str
    console_url: str
    resource_uri: str


class ListProjectsOutput(BaseModel):
    projects: list[ProjectSummary]
    total: int
    next_offset: int | None
    connection: dict
    catalog_sha256: str
    tool_count: int


@sync_to_async(thread_sensitive=True)
def list_projects(payload, context):
    identity = interface_resource()
    projects = accessible_projects(context)
    total = projects.count()
    end = payload.offset + payload.limit
    return ListProjectsOutput(
        connection=identity["connection"],
        catalog_sha256=identity["catalog_sha256"],
        tool_count=identity["tool_count"],
        projects=[
            ProjectSummary(
                id=str(project.pk),
                name=project.name,
                slug=project.slug,
                console_url=f"{settings.FRONTEND_URL.rstrip('/')}/?projectId={project.pk}",
                resource_uri=f"overmind://project/current?project_id={project.pk}",
            )
            for project in projects[payload.offset : end]
        ],
        total=total,
        next_offset=end if end < total else None,
    )


@sync_to_async(thread_sensitive=True)
def get_credit_balance(payload, context):
    observed_at = timezone.now()
    if payload.since is not None and payload.since > observed_at:
        raise MCPError("invalid_input", "since must not be in the future.")
    return GetCreditBalanceOutput(
        billing_enabled=get_billing().enabled,
        observed_at=observed_at,
        since=payload.since,
        **credit_report(context.user, since=payload.since, observed_at=observed_at),
    )


def _key_project(payload: CreateApiKeyInput, context):
    scope = context.token.scope if isinstance(context.token.scope, dict) else {}
    denial = delegation_denial(scope, payload.project_id)
    if denial:
        raise MCPError("permission_denied", denial)
    if payload.project_id is None:
        return None
    try:
        selected = UUID(str(payload.project_id))
    except ValueError:
        raise MCPError("invalid_input", "project_id must be a UUID.") from None
    project = accessible_projects(context).filter(pk=selected).first()
    if project is None:
        raise MCPError("project_required", "The project is not accessible to this connection.")
    return project


def _create_api_key(payload: CreateApiKeyInput, context) -> CreateApiKeyOutput:
    if context.user.is_guest:
        raise MCPError("permission_denied", "Create an account to continue.")
    raw, instance = APIToken.create_for_user(
        context.user,
        name=payload.name,
        project=_key_project(payload, context),
        description=payload.description,
        expires_in_days=payload.expires_in_days,
    )
    return CreateApiKeyOutput(
        id=str(instance.id),
        key=raw,
        name=instance.name,
        description=instance.description,
        prefix=instance.prefix,
        scope=instance.scope["scope"],
        project_id=str(instance.project_id) if instance.project_id else None,
        expires_at=instance.expires_at,
        created_at=instance.created_at,
    )


@sync_to_async(thread_sensitive=True)
def report_onboarding_progress(payload, context):

    activity.report_onboarding_progress(context, payload.run_id, payload.completed_steps)
    query = activity.visible(context.user, [context.project.pk], context.project.pk)
    return ReportOnboardingOutput(milestones=activity.milestones(query, "agent"))


def register_project_tools(catalog):
    from overbae.services.mcp.catalog import ToolDefinition

    catalog.register(
        ToolDefinition(
            name="get_credit_usage",
            title="Get project credit usage",
            description="Page the project's charges in credits, grouped by service, cause (such as eval_run and its id), experiment and run; filter by any of them. The project's owner pays for every charge. Pass the first page's observed_at as before on later pages: that fixes which charges appear, not their amounts, since a running container's charge grows each minute on its row. since and before filter by when a row was created; for a budget, compare spent_credits read without since at two times. Most charges post within minutes; some model calls post later. Nothing here is an estimate.",
            input_model=CreditAttributionInput,
            output_model=CreditAttributionOutput,
            read_only=True,
            idempotent=True,
            open_world=False,
            required_scopes=frozenset({"overmind:read"}),
            cost_class="free",
            async_mode="sync",
        ),
        get_credit_usage,
    )
    catalog.register(
        ToolDefinition(
            name="create_api_key",
            title="Create API key",
            description="Create a key: name, description, expiry (0=never or 30/90/180/365 days). Plaintext once. Omit project_id for account scope; project keys mint only same-project keys.",
            input_model=CreateApiKeyInput,
            output_model=CreateApiKeyOutput,
            read_only=False,
            idempotent=False,
            open_world=False,
            required_scopes=frozenset({"overmind:account:write"}),
            cost_class="free",
            async_mode="sync",
            project_scoped=False,
        ),
        sync_to_async(_create_api_key, thread_sensitive=True),
    )
    catalog.register(
        ToolDefinition(
            name="list_projects",
            title="List accessible projects",
            description="List accessible active projects. Pass project_id per tool/resource; no shared selection.",
            input_model=ListProjectsInput,
            output_model=ListProjectsOutput,
            read_only=True,
            idempotent=True,
            open_world=False,
            required_scopes=frozenset({"overmind:read"}),
            cost_class="free",
            async_mode="sync",
            project_scoped=False,
        ),
        list_projects,
    )
    catalog.register(
        ToolDefinition(
            name="get_credit_balance",
            title="Get credit balance",
            description=(
                "Read account balance, lifetime grants/spending and usage by service in credits "
                "(100/USD). Works with account and project keys; no project_id. since filters "
                "usage only; save observed_at before a budgeted task. Reporting excludes unposted "
                "charges and does not enforce a cap. Read credit_reporting in "
                "overmind://interface/current for budget tracking limits."
            ),
            input_model=GetCreditBalanceInput,
            output_model=GetCreditBalanceOutput,
            read_only=True,
            idempotent=True,
            open_world=False,
            required_scopes=frozenset({"overmind:read"}),
            cost_class="free",
            async_mode="sync",
            project_scoped=False,
        ),
        get_credit_balance,
    )

    catalog.register(
        ToolDefinition(
            name="report_onboarding_progress",
            title="Report onboarding progress",
            description="Report verified onboarding stages (0–10); reuse run_id. Roadmap: overmind://activity. No notifications.",
            input_model=ReportOnboardingInput,
            output_model=ReportOnboardingOutput,
            read_only=False,
            idempotent=True,
            open_world=False,
            required_scopes=frozenset({"overmind:account:write"}),
            cost_class="free",
            async_mode="sync",
        ),
        report_onboarding_progress,
    )


@sync_to_async(thread_sensitive=True)
def get_credit_usage(payload, context):
    if payload.since and payload.before and payload.since >= payload.before:
        raise MCPError("invalid_input", "since must precede before.")
    return CreditAttributionOutput(**project_credit_report(context.project, **payload.model_dump()))
