from asgiref.sync import sync_to_async
from django.db import transaction

from overbae.api.training_agent import (
    TrainingControlSerializer,
    TrainingExecutionSerializer,
    TrainingObservationSerializer,
)
from overbae.core.errors import InputValidationError
from overbae.models import TrainingCampaign, TrainingExecution
from overbae.services import training_campaigns, training_execution
from overbae.services.mcp.contracts.training_agent import (
    CampaignReceipt,
    ControlExecution,
    ControlReceipt,
    ExecutionReceipt,
    InspectExecution,
    InspectTrainingCampaign,
    StartTrainingCampaign,
)
from overbae.services.mcp.errors import MCPError
from overbae.tasks.training_campaigns import advance


def invoke(name, payload, context):
    if name == "start_training_campaign":
        try:
            with transaction.atomic():
                campaign = training_campaigns.create(
                    context.project, user=context.user, **payload.model_dump(mode="json")
                )
                transaction.on_commit(lambda: advance.delay(str(campaign.pk)), robust=True)
            return CampaignReceipt(campaign=training_campaigns.describe(campaign))
        except InputValidationError as exc:
            raise MCPError("invalid_training_campaign", exc.detail) from exc
    if name in {"inspect_training_campaign", "stop_training_campaign"}:
        campaign = TrainingCampaign.objects.filter(
            pk=payload.campaign, project=context.project
        ).first()
        if campaign is None:
            raise MCPError(
                "campaign_not_found", "The training campaign is unavailable in this project"
            )
        if name == "stop_training_campaign":
            campaign = training_campaigns.stop(campaign)
        return CampaignReceipt(campaign=training_campaigns.describe(campaign))
    execution = (
        TrainingExecution.objects.filter(pk=payload.execution, job__project=context.project)
        .select_related("program")
        .prefetch_related("controls")
        .first()
    )
    if execution is None:
        raise MCPError(
            "execution_not_found", "The training execution is unavailable in this project"
        )
    if name == "inspect_training_execution":
        events = list(
            execution.observations.filter(sequence__gt=payload.after).order_by("sequence")[:100]
        )
        return ExecutionReceipt(
            execution=TrainingExecutionSerializer(execution).data,
            events=TrainingObservationSerializer(events, many=True).data,
            next_after=events[-1].sequence if events else payload.after,
        )
    try:
        control = training_execution.request_control(
            execution, origin="user", **payload.model_dump(exclude={"execution"})
        )
    except InputValidationError as exc:
        raise MCPError("invalid_training_control", exc.detail) from exc
    return ControlReceipt(control=TrainingControlSerializer(control).data)


def register_training_agent_tools(catalog):
    from overbae.services.mcp.catalog import ToolDefinition

    for name, request, response, description, read_only in (
        (
            "stop_training_campaign",
            InspectTrainingCampaign,
            CampaignReceipt,
            "Stop campaign training and qualification; retain evidence.",
            False,
        ),
        (
            "start_training_campaign",
            StartTrainingCampaign,
            CampaignReceipt,
            "Start paid live training supervision. Defaults are editable; fixed_recipe holds constraints. One budget covers trials, investigations and qualification.",
            False,
        ),
        (
            "inspect_training_campaign",
            InspectTrainingCampaign,
            CampaignReceipt,
            "Read campaign trials, costs and development evidence.",
            True,
        ),
        (
            "inspect_training_execution",
            InspectExecution,
            ExecutionReceipt,
            "Read the retained program, qualification, configuration, controls and live events.",
            True,
        ),
        (
            "control_training_execution",
            ControlExecution,
            ControlReceipt,
            "Request an optimizer-boundary control within the existing allowance. Poll its receipt to confirm application. Finish retains the best development checkpoint.",
            False,
        ),
    ):

        async def handler(payload, context, name=name):
            return await sync_to_async(invoke, thread_sensitive=True)(name, payload, context)

        catalog.register(
            ToolDefinition(
                name=name,
                title=name.replace("_", " ").capitalize(),
                description=description,
                input_model=request,
                output_model=response,
                read_only=read_only,
                idempotent=True,
                open_world=not read_only,
                required_scopes=frozenset({"overmind:read" if read_only else "overmind:train"}),
                cost_class="free" if read_only else "gpu",
                async_mode="sync",
            ),
            handler,
        )
