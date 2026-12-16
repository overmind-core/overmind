from asgiref.sync import sync_to_async
from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.models import ResearchAssignment
from overbae.services import (
    research,
    research_qualification,
    research_questions,
)
from overbae.services.mcp.contracts.research import (
    AnswerResearchQuestion,
    InspectResearch,
    QualifyResearch,
    ResearchReceipt,
    ResumeResearch,
    StartResearch,
    StopResearch,
)
from overbae.services.mcp.errors import MCPError
from overbae.tasks.research import advance, qualify


def invoke(name, payload, context):
    try:
        if name == "start_research_assignment":
            with transaction.atomic():
                assignment = research.create(
                    context.project, user=context.user, **payload.model_dump(mode="json")
                )
                owner = assignment.agents.get(parent__isnull=True)
                transaction.on_commit(lambda: advance.delay(str(owner.pk)), robust=True)
        else:
            assignment = ResearchAssignment.objects.filter(
                project=context.project, pk=payload.assignment
            ).first()
            if assignment is None:
                raise MCPError(
                    "research_not_found", "The research assignment is unavailable in this project"
                )
            if name == "answer_research_question":
                with transaction.atomic():
                    values = payload.model_dump(exclude={"assignment"})
                    if assignment.experiment_revision_id:
                        raise InputValidationError("This assignment is archived")
                    research_questions.answer(assignment, **values)
                    owner = assignment.agents.get(parent__isnull=True)
                    transaction.on_commit(lambda: advance.delay(str(owner.pk)), robust=True)
            elif name == "stop_research_assignment":
                assignment = research.stop(assignment)
            elif name == "resume_research_assignment":
                with transaction.atomic():
                    assignment = research.resume(
                        assignment,
                        request_key=payload.request_key,
                        instructions=payload.instructions,
                        max_model_calls=payload.max_model_calls,
                    )
                    owner = assignment.agents.get(parent__isnull=True)
                    transaction.on_commit(lambda: advance.delay(str(owner.pk)), robust=True)
            elif name == "qualify_research_model":
                with transaction.atomic():
                    qualification = research_qualification.request(
                        assignment, **payload.model_dump(exclude={"assignment"})
                    )
                    transaction.on_commit(lambda: qualify.delay(str(qualification.pk)), robust=True)
        return ResearchReceipt(
            assignment=research.describe(assignment, after=getattr(payload, "after", 0))
        )
    except InputValidationError as exc:
        raise MCPError("invalid_research_assignment", exc.detail) from exc


def register_research_tools(catalog):
    from overbae.services.mcp.catalog import ToolDefinition

    for name, request, description, read_only in (
        (
            "start_research_assignment",
            StartResearch,
            "Delegate research under one shared budget for code, helpers, data, experiments and qualification.",
            False,
        ),
        (
            "inspect_research_assignment",
            InspectResearch,
            "Read research progress, team, reviews, dependencies, receipts, artifacts and remaining budget.",
            True,
        ),
        (
            "answer_research_question",
            AnswerResearchQuestion,
            "Answer a pending question. internet_access needs explicit user approval. Authority/deadline remain.",
            False,
        ),
        (
            "resume_research_assignment",
            ResumeResearch,
            "Resume an investigation; max_model_calls extends only the call ceiling. Evidence, spend, locks, budget and deadline remain.",
            False,
        ),
        (
            "qualify_research_model",
            QualifyResearch,
            "Qualify a locked binary-probability artifact on sealed data without labels, under the shared budget.",
            False,
        ),
        (
            "stop_research_assignment",
            StopResearch,
            "Stop owned work; poll until provider exit. Retains evidence.",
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
                output_model=ResearchReceipt,
                read_only=read_only,
                idempotent=True,
                open_world=not read_only,
                required_scopes=frozenset({"overmind:read" if read_only else "overmind:train"}),
                cost_class="free" if read_only else "compute",
                async_mode="sync",
            ),
            handler,
        )
