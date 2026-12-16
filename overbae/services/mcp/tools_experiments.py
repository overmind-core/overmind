from asgiref.sync import sync_to_async
from django.db import transaction
from django.db.models import Q

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import ResearchAction, ResearchExperiment
from overbae.services import (
    experiment_engine,
    experiment_operator,
    experiment_plans,
    experiment_source,
    research_experiments,
    research_triggers,
)
from overbae.services.mcp.contracts.common import JobReceipt, ResourceLinkContract
from overbae.services.mcp.contracts.experiments import (
    AutomationReceipt,
    ConfigureExperimentTrigger,
    ExperimentReceipt,
    InspectExperiment,
    PreviewExperimentCell,
    SaveExperimentSource,
    StartExperimentRun,
    SubmitExperimentEvent,
)
from overbae.services.mcp.errors import MCPError


def invoke(name, payload, context):
    experiment = ResearchExperiment.objects.filter(
        project=context.project, pk=payload.experiment, deleted_at__isnull=True
    ).first()
    if experiment is None:
        raise MCPError("experiment_not_found", "The experiment is unavailable in this project")
    try:
        arguments = payload.model_dump(mode="json", exclude={"experiment"})
        if name == "configure_experiment_trigger":
            result = research_triggers.configure(
                experiment,
                context.user,
                operation=payload.operation,
                trigger_id=payload.trigger,
                payload=arguments["payload"],
            )
            return AutomationReceipt(
                trigger=result,
                resource={
                    "uri": f"overmind://experiments/{experiment.pk}/automation",
                    "title": "Experiment automation",
                },
            )
        if name == "submit_experiment_event":
            result = research_triggers.receive(experiment, context.user, arguments)
            return AutomationReceipt(
                event=result,
                resource={
                    "uri": f"overmind://experiments/{experiment.pk}/automation",
                    "title": "Experiment automation",
                },
            )
        if name == "inspect_experiment" and payload.automation:
            return ExperimentReceipt(
                experiment=research_triggers.inspect(
                    experiment,
                    cursor=payload.cursor,
                    limit=payload.page_size,
                    evidence_fire=payload.evidence_fire,
                    evidence_cursor=payload.evidence_cursor,
                )
            )
        if name == "inspect_experiment" and payload.operator:
            return ExperimentReceipt(
                experiment=experiment_operator.journal(
                    experiment, after=payload.after, limit=payload.page_size
                )
            )
        if name == "inspect_experiment" and payload.decisions:
            decisions = ResearchAction.objects.filter(
                Q(agent__assignment__experiment_revision__experiment=experiment)
                | Q(agent__assignment__execution_mandate__experiment=str(experiment.pk)),
                agent__assignment__project_id=experiment.project_id,
                tool="experiment_decision",
            ).order_by("created_at", "pk")
            if payload.cursor:
                anchor = decisions.filter(pk=payload.cursor).first()
                if anchor is None:
                    raise InputValidationError("The decision cursor is unavailable")
                decisions = decisions.filter(
                    Q(created_at__gt=anchor.created_at)
                    | Q(created_at=anchor.created_at, pk__gt=anchor.pk)
                )
            page = list(decisions[: payload.page_size + 1])
            return ExperimentReceipt(
                experiment={
                    "decisions": [
                        {"id": str(item.pk), "state": item.state, "decision": item.result}
                        for item in page[: payload.page_size]
                    ],
                    "next_cursor": str(page[payload.page_size - 1].pk)
                    if len(page) > payload.page_size
                    else None,
                }
            )
        if name == "start_experiment_run":
            # Worker imports the execution domain when it receives the committed task.
            from overbae.tasks.research import advance_flow

            run = experiment_engine.start(experiment, context.user, budget={}, **arguments)
            transaction.on_commit(lambda: advance_flow.delay(str(run.pk)))
            return ExperimentReceipt(experiment=research_experiments.run_record(run))
        if name == "save_experiment_source":
            return ExperimentReceipt(
                experiment=experiment_source.page(
                    experiment_source.save(experiment, context.user, **arguments)
                )
            )
        if name == "preview_experiment_cell":
            run = experiment_source.preview(experiment, context.user, **arguments)
            return JobReceipt(
                kind="dataset_pipeline",
                id=run["id"],
                status=run["state"],
                resource=ResourceLinkContract(
                    uri=f"overmind://jobs/dataset_pipeline/{run['id']}", title="Preparation preview"
                ),
            )
        if payload.plan:
            return ExperimentReceipt(
                experiment=experiment_plans.resolve(
                    experiment,
                    revision=payload.revision or experiment.version,
                    parameters=payload.parameters,
                    reuse_run=payload.reuse_run,
                    rerun_from=payload.rerun_from,
                )
            )
        if payload.node:
            source = experiment_source.inspect(
                experiment,
                revision=payload.revision or experiment.version,
                node=payload.node,
                run=payload.run,
            )
            return ExperimentReceipt(
                experiment=experiment_source.page(
                    source, payload.file, payload.offset, payload.limit
                )
            )
        revision = experiment.revisions.filter(
            number=payload.revision or experiment.version
        ).first()
        if revision is None:
            raise InputValidationError("The experiment revision is unavailable")
        return ExperimentReceipt(
            experiment={
                "id": str(experiment.pk),
                "name": experiment.name,
                **research_experiments.flow(context.project, revision),
            }
        )
    except (InputValidationError, DatasetError) as exc:
        raise MCPError(getattr(exc, "code", "invalid_experiment"), exc.detail) from exc


def register_experiment_tools(catalog):
    from overbae.services.mcp.catalog import ToolDefinition

    for name, request, response, description, read_only in (
        (
            "configure_experiment_trigger",
            ConfigureExperimentTrigger,
            AutomationReceipt,
            "Configure a durable trigger. Updates require expected_version; retry with the same request key. Pins authority/revision. Integration maps events to parameters; include_existing enables backfill. Returns configuration.",
            False,
        ),
        (
            "submit_experiment_event",
            SubmitExperimentEvent,
            AutomationReceipt,
            "Record an event before admission; evidence grants no authority. Retry with the same request_key.",
            False,
        ),
        (
            "inspect_experiment",
            InspectExperiment,
            ExperimentReceipt,
            "Read flow, plan=true for work/costs, operator=true for journal. Page source with file/offset/limit.",
            True,
        ),
        (
            "save_experiment_source",
            SaveExperimentSource,
            ExperimentReceipt,
            "Save source with expected_version; conflicts reject. Existing runs keep revisions. No execution.",
            False,
        ),
        (
            "preview_experiment_cell",
            PreviewExperimentCell,
            JobReceipt,
            "Preview a Python cell and dependencies on 1–1000 rows. No publication/training. Poll dataset_pipeline.",
            False,
        ),
        (
            "start_experiment_run",
            StartExperimentRun,
            ExperimentReceipt,
            "Run the inspected plan; stale plans reject. Retry with the same request_key. operator=suggest journals; remediate retries/corrects. Poll results.",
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
                open_world=name
                in {
                    "preview_experiment_cell",
                    "start_experiment_run",
                    "configure_experiment_trigger",
                    "submit_experiment_event",
                },
                required_scopes=frozenset(
                    {
                        "overmind:read"
                        if read_only
                        else "overmind:train"
                        if name
                        in {
                            "start_experiment_run",
                            "configure_experiment_trigger",
                            "submit_experiment_event",
                        }
                        else "overmind:data:write"
                    }
                ),
                cost_class="compute"
                if name in {"preview_experiment_cell", "start_experiment_run"}
                else "free",
                async_mode="job"
                if name in {"preview_experiment_cell", "start_experiment_run"}
                else "sync",
            ),
            handler,
        )
