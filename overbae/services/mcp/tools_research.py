from asgiref.sync import sync_to_async
from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.models import ResearchAssignment
from overbae.services import (
    experiment_conversation,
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
                        experiment_conversation.send(
                            assignment.experiment_revision.experiment, context.user, **values
                        )
                    else:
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
            "Delegate a capability or modelling task to the autonomous research engineer. One bounded budget covers code, helpers, data work, experiments and qualification. External research and data are not required.",
            False,
        ),
        (
            "inspect_research_assignment",
            InspectResearch,
            "Read research progress, specialist responsibilities, handoff reviews and dependencies, measured receipts, retained artifacts and remaining shared budget.",
            True,
        ),
        (
            "answer_research_question",
            AnswerResearchQuestion,
            "Answer a pending user_question from inspect_research_assignment events with its exact question ID and the user's response. Wakes the waiting lead within the existing run's authority and deadline. A question carrying internet_access is an approval: pass approved=true only when the user approved opening the workspace network. Never invent the user's answer.",
            False,
        ),
        (
            "resume_research_assignment",
            ResumeResearch,
            "Continue a stopped investigation or explicitly follow up a completed result. The previous result remains in the continuation receipt. An explicit max_model_calls can extend a reached call ceiling. All calls, artifacts, spend, selection locks and the monetary budget and deadline remain retained.",
            False,
        ),
        (
            "qualify_research_model",
            QualifyResearch,
            "Independently reload a locked binary-probability model artifact on this assignment's sealed cell. Predictions execute without labels in isolated compute; costs share the assignment budget.",
            False,
        ),
        (
            "stop_research_assignment",
            StopResearch,
            "Stop the assignment and its owned helpers, workspaces and training. Poll until provider exit is confirmed; evidence is retained.",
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
