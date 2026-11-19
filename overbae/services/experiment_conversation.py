from uuid import UUID

from django.db import transaction
from django.db.models import F, Max
from django.db.models.functions import JSONObject

from overbae.core.errors import InputValidationError
from overbae.models import (
    ExperimentNodeExecution,
    ResearchAction,
    ResearchAssignment,
    ResearchExperiment,
    ResearchExperimentMessage,
    TrainingTrial,
)
from overbae.services import (
    context_graph,
    research,
    research_experiments,
    research_questions,
    research_requests,
)


def message_record(message):
    return {
        "id": f"{message.assignment_id}:{message.pk}",
        "role": "user",
        "text": message.text,
        "status": message.state,
        "revision": message.revision,
        "queue_position": message.position,
    }


@transaction.atomic
def send(experiment, user, *, text, request_key, question=None):
    experiment = ResearchExperiment.objects.select_for_update().get(pk=experiment.pk)
    identity = context_graph.fingerprint(
        {"text": text, **({"question": str(question)} if question else {})}
    )
    previous = experiment.messages.filter(request_key=request_key).first()
    if previous:
        if previous.fingerprint != identity:
            raise InputValidationError("This message request key has different text")
        return previous.assignment
    run = (
        ResearchAssignment.objects.filter(
            experiment_revision__experiment=experiment, execution__isnull=True
        )
        .order_by("-created_at")
        .first()
    )
    if question and run is None:
        raise InputValidationError("This question is no longer waiting for an answer")
    initial = run is None
    resumed = False
    budget = {}
    if initial:
        run = research_experiments.start(
            experiment,
            user,
            revision=experiment.version,
            request_key=request_key,
            budget=budget,
            instructions=text,
            scoped=True,
        )
        research.event(run, "request_received", {"instructions": text, "request_key": request_key})
    else:
        run = ResearchAssignment.objects.select_for_update().get(pk=run.pk)
        if question and run.state != "running":
            raise InputValidationError("This question is no longer waiting for an answer")
        if run.state == "stopping":
            raise InputValidationError("Wait for the run to stop before sending another message")
        if run.state in research.TERMINAL:
            resumed = True
            run = research.resume(
                run, request_key=request_key, instructions=text, renewal_budget=budget
            )
    answering = question or (
        entry.payload["question"]
        if (entry := research_questions.pending(run)) and run.state == "running"
        else None
    )
    if answering:
        research_questions.answer(run, question=answering, text=text, request_key=request_key)
    position = (run.user_messages.aggregate(last=Max("position"))["last"] or 0) + 1
    ResearchExperimentMessage.objects.create(
        experiment=experiment,
        assignment=run,
        created_by=user,
        request_key=request_key,
        fingerprint=identity,
        text=text,
        position=position,
        state="delivered" if initial or resumed or answering else "pending",
    )
    return run


@transaction.atomic
def deliver(agent):
    if agent.parent_id or not agent.assignment.experiment_revision_id:
        return
    run = ResearchAssignment.objects.select_for_update().get(pk=agent.assignment_id)
    if run.state != "running":
        return
    scope = research_requests.current(agent)
    if (
        scope
        and scope["mode"] in {"pending", "edit"}
        and not run.events.filter(kind="request_completed", payload__request=scope["id"]).exists()
    ):
        return
    message = run.user_messages.filter(state="pending").order_by("position", "created_at").first()
    if message is None:
        return
    research.event(
        run,
        "agent_message",
        {
            "sender": "user",
            "recipient": str(agent.pk),
            "message": message.text,
            "artifacts": [],
            "user_message": str(message.pk),
        },
    )
    message.state = "delivered"
    if scope and scope["mode"] == "edit":
        research.event(
            run, "request_received", {"instructions": message.text, "message": str(message.pk)}
        )
    message.revision += 1
    message.save(update_fields=["state", "revision"])


@transaction.atomic
def control(experiment, *, message, command, revision, request_key, text=None, position=None):
    experiment = ResearchExperiment.objects.select_for_update().get(pk=experiment.pk)
    try:
        identifier = UUID(message)
    except (ValueError, TypeError) as exc:
        raise InputValidationError("Select an experiment message") from exc
    entry = experiment.messages.filter(pk=identifier).first()
    if entry is None:
        raise InputValidationError("This message is not part of the experiment")
    run = ResearchAssignment.objects.select_for_update().get(pk=entry.assignment_id)
    entry.refresh_from_db()
    change = {
        "message": message,
        "command": command,
        "revision": revision,
        "text": text,
        "position": position,
    }
    identity = context_graph.fingerprint(change)
    prior = run.events.filter(kind="message_control", payload__request_key=request_key).first()
    if prior:
        if prior.payload["fingerprint"] != identity:
            raise InputValidationError("This message control request has different arguments")
        return
    if entry.state != "pending" or entry.revision != revision or run.state != "running":
        raise InputValidationError("This message has changed or has already been delivered")
    if command == "edit":
        if not text or not text.strip():
            raise InputValidationError("Enter a message")
        entry.text = text.strip()
    elif command == "remove":
        entry.state = "removed"
    elif command == "move":
        if position is None:
            raise InputValidationError("Choose a queue position")
        queue = list(
            run.user_messages.filter(state="pending")
            .exclude(pk=entry.pk)
            .order_by("position", "created_at")
        )
        queue.insert(min(position, len(queue)), entry)
        for index, item in enumerate(queue):
            item.position = index
            item.revision += 1
            item.save(update_fields=["position", "revision"])
    entry.revision += 1
    entry.save(update_fields=["text", "state", "position", "revision"])
    research.event(run, "message_control", {"request_key": request_key, "fingerprint": identity})


def conversation(experiment):
    rows = []
    for message in experiment.messages.all():
        rows.append((message.created_at, 0, message_record(message)))
    runs = list(
        ResearchAssignment.objects.filter(experiment_revision__experiment=experiment).order_by(
            "created_at"
        )
    )
    parents = {
        f"flow-research:{node}": str(run)
        for node, run in ExperimentNodeExecution.objects.filter(
            execution__assignment__in=runs, action__tool="adaptive_research"
        ).values_list("pk", "execution_id")
    }
    children = list(
        ResearchAssignment.objects.filter(project=experiment.project, request_key__in=parents)
    )
    chat_runs = {str(child.pk): parents[child.request_key] for child in children}
    runs.extend(children)
    training_jobs = {
        str(trial.campaign_id): trial.job
        for trial in TrainingTrial.objects.filter(campaign__research_assignment__in=runs)
        .select_related("job")
        .order_by("created_at")
    }
    if not experiment.messages.exists():
        rows.append(
            (
                experiment.created_at,
                0,
                {
                    "id": f"{experiment.pk}:request",
                    "role": "user",
                    "text": experiment.objective,
                    "status": "delivered",
                },
            )
        )
    actions = (
        ResearchAction.objects.filter(agent__assignment__in=runs)
        .filter(experimentnodeexecution__isnull=True)
        .defer("arguments", "result")
        .annotate(
            chat_assignment=F("agent__assignment_id"),
            chat_parent=F("agent__parent_id"),
            chat_text=F("result__text"),
            chat_accepted=F("result__accepted"),
            chat_error=F("result__error"),
            chat_arguments=JSONObject(
                description=F("arguments__description"),
                operation=F("arguments__operation"),
                name=F("arguments__name"),
                describe=F("arguments__describe"),
                code=F("arguments__code"),
            ),
        )
        .order_by("created_at")
    )
    for action in actions:
        prefix = f"{chat_runs.get(str(action.chat_assignment), action.chat_assignment)}:{action.pk}"
        if action.tool == "model":
            text = action.chat_text
            if text and action.chat_parent is None and action.chat_accepted is not False:
                rows.append(
                    (
                        action.created_at,
                        1,
                        {"id": prefix, "role": "assistant", "text": text, "status": "completed"},
                    )
                )
            continue
        args = action.chat_arguments
        if action.state not in {"failed", "unknown", "denied"} and (
            args.get("describe")
            or action.tool
            in {
                "ask_user",
                "remember",
                "inbox",
                "message_agent",
                "wait",
                "inspect_agent",
                "inspect_action",
                "workspace_lease",
                "campaign_allocation",
                "benchmark_allocation",
                "flow_allocation",
            }
        ):
            continue
        tool = (
            "python"
            if action.tool == "workspace" and args.get("operation") == "python"
            else action.tool
        )
        title = (
            args.get("description")
            or (
                f"{args['operation']} {action.tool}"
                if args.get("operation") and tool != "python"
                else None
            )
            or args.get("name")
            or action.tool.replace("_", " ")
        )
        if args.get("describe"):
            title = f"{title} contract"
        state = {"pending": "preparing", "unknown": "failed", "denied": "failed"}.get(
            action.state, action.state
        )
        rows.append(
            (
                action.created_at,
                2,
                {
                    "id": prefix,
                    "role": "activity",
                    "text": str(title).replace("_", " "),
                    "status": state,
                    "tool": tool,
                    "code": (args.get("code") or "") if tool == "python" else "",
                    "error": action.chat_error
                    if action.state in {"failed", "unknown", "denied"}
                    else None,
                },
            )
        )
    for run in runs:
        pending_question = research_questions.pending(run)
        answered = set(
            run.events.filter(kind="question_answered").values_list("payload__question", flat=True)
        )
        for entry in run.events.filter(kind="user_question"):
            question = entry.payload["question"]
            rows.append(
                (
                    entry.created_at,
                    2,
                    {
                        "id": f"{run.pk}:{question}:question",
                        "role": "assistant",
                        "text": "Questions",
                        "questions": entry.payload["questions"],
                        "question": question,
                        "status": "question_answered"
                        if question in answered
                        else "question_cancelled"
                        if run.state in research.TERMINAL
                        or pending_question is None
                        or pending_question.pk != entry.pk
                        else "question_pending",
                    },
                )
            )
        if hasattr(run, "execution"):
            for node in run.execution.nodes.filter(scope__parent__isnull=True).select_related(
                "scope", "action"
            ):
                if node.state == "pending":
                    continue
                definition = next(
                    item for item in node.scope.document["nodes"] if item["id"] == node.node
                )
                if definition["kind"] in {"data", "model", "join"} and not node.error:
                    continue
                state = {
                    "waiting": "running",
                    "skipped": "completed",
                    "cancelled": "failed",
                }.get(node.state, node.state)
                title = definition["title"]
                if node.state == "waiting" and definition["kind"] == "train":
                    job = (
                        training_jobs.get(str(node.action.result.get("id")))
                        if node.action_id
                        else None
                    )
                    if job is None or job.status in {
                        "queued",
                        "preparing",
                        "preprocessing",
                        "awaiting_launch",
                        "submission_unknown",
                    }:
                        state = "preparing"
                        title = f"Preparing training · {title}"
                rows.append(
                    (
                        node.started_at or run.created_at,
                        2,
                        {
                            "id": f"{run.pk}:{node.pk}",
                            "role": "activity",
                            "text": title,
                            "status": state,
                            "tool": "python"
                            if node.action_id and node.action.tool == "workspace"
                            else node.action.tool
                            if node.action_id
                            else definition["kind"],
                            "error": node.error or None,
                            "code": node.action.arguments.get("code", "")
                            if node.action_id and node.action.tool == "workspace"
                            else "",
                        },
                    )
                )
        if run.state in research.TERMINAL:
            result = run.result
            text = (
                result.get("summary")
                or result.get("error")
                or {
                    "model_call_limit": "The run reached its model-call limit.",
                    "admission_denied": "The run no longer has authority or time to start another action.",
                }.get(result.get("reason"))
                or (result.get("reason") or "").replace("_", " ")
                or run.state.replace("_", " ")
            )
            previous = next(
                (
                    row[2]["text"]
                    for row in reversed(rows)
                    if row[2]["role"] == "assistant" and row[2]["id"].startswith(f"{run.pk}:")
                ),
                None,
            )
            if (
                run.state not in {"cancelled", "blocked", "exhausted"}
                and previous
                and previous.strip() == str(text).strip()
            ):
                continue
            rows.append(
                (
                    run.completed_at or run.created_at,
                    3,
                    {
                        "id": f"{chat_runs[str(run.pk)]}:{run.pk}:outcome"
                        if str(run.pk) in chat_runs
                        else f"{run.pk}:outcome",
                        "role": "assistant",
                        "text": str(text),
                        "status": "cancelled"
                        if run.state == "cancelled"
                        else "interrupted"
                        if run.state in {"blocked", "exhausted"}
                        else "completed",
                    },
                )
            )
    return [row for _, _, row in sorted(rows, key=lambda item: (item[0], item[1]))]
