import json
import logging
import shutil
import time
from contextlib import ExitStack
from dataclasses import replace
from itertools import islice
from pathlib import Path, PurePosixPath

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from overbae.core.errors import DatasetError, InputValidationError
from overbae.models import (
    Cell,
    Dataset,
    DatasetPipelineBinding,
    DatasetPipelineRun,
    Project,
    ResearchAction,
    ResearchAssignment,
    WorkshopTask,
)
from overbae.services import activity, execution_mandates, operational_progress, research_wakes
from overbae.services.datasets import (
    events,
    frames,
    heartbeat,
    lineage,
    measure,
    partition,
    pipeline_execution,
    pipeline_graph,
    pipeline_packages,
    pipeline_runner,
    rows,
    store,
    transform_checks,
    workbench,
)
from overbae.services.workshop_agent import lifecycle as workshop_lifecycle

logger = logging.getLogger(__name__)
# Seconds between row counts while a step's output is written and measured.
ROW_REPORT_SECONDS = 2.0
SCRATCH_BYTES = 8 * 1024**3
SCRATCH_FREE_BYTES = 512 * 1024**2


class RunStoppedError(Exception):
    """The attempt no longer holds its run, so it ends and writes nothing more."""


class Attempt:
    """One worker's hold on a run: the lease it renews and what it measured so far."""

    def __init__(self, run):
        self.run = run
        self.started = self.checkpoint = time.monotonic()
        self.started_at = self.stage_started_at = timezone.now().isoformat()
        self.queue_seconds = round(max(0, (timezone.now() - run.created_at).total_seconds()), 3)
        self.stage = None
        self.stage_seconds = {}
        self.rows_done = None
        self.reported_at = 0.0
        self.receipts = []
        self.files = None
        self.pinned = (run.dataset.intent, run.dataset.capability_id)
        self.group_by = run.dataset.source_spec.get("split", {}).get("group_by", [])
        self.scratch = None
        self.resources = ExitStack()
        beat = heartbeat.hold(self.held(), owner=f"pipeline lease {run.pk}")
        self.resources.callback(beat.set)

    def held(self):
        return DatasetPipelineRun.objects.filter(
            pk=self.run.pk, state="running", attempt=self.run.attempt
        )

    @property
    def steps(self):
        if self.run.pipeline_id:
            return self.run.pipeline.steps
        return [{"name": self.run.specification["name"] or "External transformation"}]

    def advance(self, stage, *, beat=False):
        if not self.report(stage, beat=beat):
            raise RunStoppedError

    def report(self, stage, *, beat=False) -> bool:
        """Save the stage and renew the lease. False once the run is no longer this
        attempt's; an owner that may not prepare data any more cancels it here."""
        self._time(stage)
        run = self.run
        run.result = self._result()
        if not self.held().update(
            result=run.result, updated_at=timezone.now(), lease_until=heartbeat.lease_end()
        ):
            return False
        operational_progress.record(
            run.dataset.project_id,
            "dataset_pipeline",
            run.pk,
            run.attempt,
            stage=stage,
            status="complete" if stage == "completed" else "running",
            completed=len([r for r in self.receipts if r["state"] == "completed"]),
            total=len(run.pipeline.steps) if run.pipeline_id else 1,
            unit="steps",
            heartbeat_at=timezone.now() if beat else None,
            facts={
                "runtime": run.pipeline.package.manifest["runtime"]
                if run.pipeline_id
                else "platform",
                "total_rows": run.source.rows,
                "attempt": str(run.attempt),
            },
        )
        try:
            authorize_execution(run)
        except (DatasetError, InputValidationError):
            workbench.cancel_run(run.dataset.project, run.pk)
            return False
        return True

    def count(self, stage, done):
        """Report rows done, at most every few seconds: each report writes the run row."""
        now = time.monotonic()
        if stage == self.stage and now - self.reported_at < ROW_REPORT_SECONDS:
            return
        # One run must not fill the worker's volume for every other run on it.
        used = sum(item.stat().st_size for item in self.scratch.rglob("*") if item.is_file())
        if used > SCRATCH_BYTES or shutil.disk_usage(self.scratch).free < SCRATCH_FREE_BYTES:
            raise ValueError("Workshop scratch capacity reached; no version was published.")
        if stage != self.stage:
            self.advance(stage)
        self.rows_done, self.reported_at = done, now
        self.advance(stage, beat=True)

    def _time(self, stage):
        now = time.monotonic()
        if self.stage is not None:
            spent = self.stage_seconds.get(self.stage, 0) + now - self.checkpoint
            self.stage_seconds[self.stage] = round(spent, 3)
        if stage != self.stage:
            self.rows_done = None
            self.stage_started_at = timezone.now().isoformat()
            if self.stage is not None:
                logger.info(
                    "Pipeline stage finished",
                    extra={
                        "run": str(self.run.pk),
                        "dataset": str(self.run.dataset_id),
                        "stage": self.stage,
                        "seconds": self.stage_seconds[self.stage],
                        "source_rows": self.run.source.rows,
                    },
                )
        self.checkpoint, self.stage = now, stage

    def _result(self):
        run, receipts = self.run, self.receipts
        return {
            **({"definition": run.result["definition"]} if "definition" in run.result else {}),
            "stage": self.stage,
            "source_rows": run.source.rows,
            "started_at": self.started_at,
            "queue_seconds": self.queue_seconds,
            "stage_started_at": self.stage_started_at,
            "stage_seconds": dict(self.stage_seconds),
            "seconds": round(self.checkpoint - self.started, 3),
            "steps": receipts,
            **({"rows_done": self.rows_done} if self.rows_done is not None else {}),
            "mode": run.mode,
            "attempt": str(run.attempt),
            "revision_fingerprint": run.pipeline.fingerprint if run.pipeline_id else None,
            **(
                {"output_rows": receipts[-1]["output_rows"]}
                if receipts and "output_rows" in receipts[-1]
                else {}
            ),
        }


def execute(run_id, *, script_executor=None):
    run = _take(run_id, script_executor)
    if run is None:
        return
    # Open pages read the run's start from the stream, as its queueing and its end.
    transaction.on_commit(lambda: events.publish(run.dataset_id, {"type": "dataset_changed"}))
    attempt = Attempt(run)
    try:
        _verify(attempt)
        source = _open_source(attempt)
        outputs = _run_steps(attempt, source, script_executor)
        if run.mode == "preview":
            _finish_preview(attempt)
        else:
            _publish(attempt, outputs)
    except RunStoppedError:
        pass
    except pipeline_runner.SandboxLostError:
        workbench.hand_off(run_id, attempt=run.attempt)
    except (ValueError, rows.RowStoreError, DatasetError) as exc:
        workbench.fail(run_id, str(exc)[:1000], attempt=run.attempt)
    except Exception:
        logger.exception("Pipeline run failed: %s", run_id)
        workbench.fail(
            run_id,
            "Transformation failed. Inspect the recipe and source columns; no version was published.",
            attempt=run.attempt,
        )
    finally:
        attempt.resources.close()
        research_wakes.native_request(run.request_key)


def _take(run_id, script_executor):
    """The run, claimed for this worker, or None when it may not or cannot run now."""
    candidate = (
        DatasetPipelineRun.objects.select_related(
            "pipeline__package", "dataset__project", "source__dataset__project"
        )
        .filter(pk=run_id)
        .first()
    )
    if candidate is None or candidate.state != "queued":
        return None
    try:
        authorize_execution(candidate)
    except (DatasetError, InputValidationError) as exc:
        workbench.fail(candidate.pk, str(exc))
        return None
    if candidate.pipeline_id:
        try:
            _check_definition(candidate)
        except (DatasetError, OSError) as exc:
            workbench.fail(candidate.pk, str(exc))
            return None
        if script_executor is None:
            return None
    if not _claim(candidate):
        return None
    return (
        DatasetPipelineRun.objects.select_related(
            "dataset__capability",
            "pipeline__package",
            "source",
            "artifact",
            "created_by",
            "binding",
        )
        .filter(pk=run_id, attempt=candidate.attempt)
        .first()
    )


def _check_definition(run):
    """The package is resolved again in the run's project: bytes replaced or moved after
    admission fail the run before anything executes."""
    recipe = workbench.resolve_pipeline(
        run.dataset.project,
        run.pipeline_id,
        parameters=run.specification.get("parameters") or {},
    )
    admitted = run.result.get("definition")
    if admitted is not None and admitted != workbench.execution_definition(recipe):
        raise DatasetError(
            "The executable definition differs from its admitted receipt.", code="pipeline"
        )


@transaction.atomic
def _claim(run) -> bool:
    """Take the run when its project runs fewer than its limit. A run whose worker was lost
    holds its place until its lease lapses."""
    Project.objects.lock(run.dataset.project_id)
    now = timezone.now()
    running = DatasetPipelineRun.objects.filter(
        dataset__project=run.dataset.project_id, state="running", lease_until__gt=now
    ).count()
    return running < settings.WORKSHOP_PROJECT_CONCURRENCY and bool(
        DatasetPipelineRun.objects.filter(pk=run.pk, state="queued", attempt=run.attempt).update(
            state="running", updated_at=now, lease_until=heartbeat.lease_end()
        )
    )


def authorize_execution(run):
    """A run that Research or a Workshop task started executes only while that owner may
    still prepare data from the run's source."""
    owners = set()
    action = None
    project_id = run.dataset.project_id
    if owner := (run.specification.get("context") or {}).get("assignment"):
        owners.add(owner)
    if run.request_key.startswith("research:"):
        action = (
            ResearchAction.objects.filter(
                pk=run.request_key.split(":", 1)[1], agent__assignment__project_id=project_id
            )
            .select_related("agent")
            .first()
        )
        if action is None:
            raise DatasetError("Pipeline execution owner is unavailable.", code="permission_denied")
        owners.add(action.agent.assignment_id)
    if run.request_key.startswith("workshop:"):
        task = WorkshopTask.objects.filter(
            pk=run.request_key.split(":")[1], project_id=project_id
        ).first()
        if task is None:
            raise DatasetError("Pipeline Workshop owner is unavailable.", code="permission_denied")
        workshop_lifecycle.mutation(task, continuation=True)
        workshop_lifecycle.source(task, run.source, continuation=True)
    for identifier in owners:
        owner = ResearchAssignment.objects.filter(pk=identifier, project_id=project_id).first()
        if owner is None:
            raise DatasetError("Pipeline execution owner is unavailable.", code="permission_denied")
        mandate = (
            execution_mandates.require_action_continuation(action, "prepare")
            if action is not None and action.agent.assignment_id == owner.pk
            else execution_mandates.require_continuation(owner, "prepare")
        )
        execution_mandates.require_cell(mandate, run.source, assignment=owner)


def _verify(attempt):
    """The pinned source, revision and artifact are still the ones admitted."""
    run = attempt.run
    attempt.advance("verifying_source")
    if run.source.fingerprint != run.source_fingerprint:
        raise ValueError("The pinned source fingerprint changed before execution.")
    if run.pipeline_id:
        recipe = run.pipeline
        saved = {
            **(
                {"dataset": str(recipe.authoring_dataset_id)} if recipe.authoring_dataset_id else {}
            ),
            "name": recipe.name,
            "steps": recipe.steps,
            "package": str(recipe.package_id),
            "pipeline": str(recipe.family) if recipe.parent_id else "",
            "expected_revision": recipe.revision - 1 if recipe.parent_id else None,
            "derived_from": str(recipe.derived_from_id or ""),
        }
        if workbench.digest(saved) != recipe.fingerprint:
            raise ValueError("The saved revision fingerprint changed before execution.")
        attempt.files = pipeline_packages.files(recipe.package)
    if run.artifact:
        attempt.advance("verifying_artifact")
        if run.artifact.fingerprint != run.artifact_fingerprint:
            raise ValueError("The artifact fingerprint changed before execution.")
        rows.verify(run.artifact)


def _open_source(attempt) -> store.Frame:
    """The source version's rows: its first ones only for a preview."""
    run = attempt.run
    attempt.scratch = attempt.resources.enter_context(pipeline_runner.scratch())
    source = frames.of(run.source)
    if run.mode != "preview":
        return source
    count = min(run.specification["preview_rows"], source.rows)
    held = _intact(source.holding(range(count)) if count else source)
    preview = store.write_rows(
        attempt.scratch,
        islice(store.iter_rows(held, to_write=True), count),
        store.read_manifest(held),
    )
    lineage.write(preview, islice(lineage.read(held), count))
    return preview


def _intact(frame) -> store.Frame:
    """``frame``, once its files are found to be the ones its version lists."""
    if any(part.kept for part in frame.parts) and store.stored(frame) != frame:
        raise rows.RowStoreError("The source's files have changed since it was published.")
    return frame


def _run_steps(attempt, source, script_executor) -> list[tuple[store.Frame, dict]]:
    """Each step's output frame and its measurements, in step order."""
    run, steps = attempt.run, attempt.steps
    flow = pipeline_graph.describe(steps, files=attempt.files)
    # Outputs are measured for the intent publication gives the dataset.
    for field, value in declared_intent(run.dataset, steps[-1].get("consumer")).items():
        setattr(run.dataset, field, value)
    written = {"source": source}
    outputs = []
    for step, node in zip(steps, flow["nodes"], strict=True):
        condition = next(e["condition"] for e in flow["edges"] if e["target"] == node["id"])
        inputs = [written[identity] for identity in node["inputs"]]
        output, measured = _run_step(attempt, step, node, condition, inputs, script_executor)
        outputs.append((output, measured))
        written[node["id"]] = output
    return outputs


def _run_step(attempt, step, node, condition, inputs, script_executor):
    run, stage = attempt.run, f"step_{node['step'] + 1}"
    source = pipeline_execution.merge_inputs(node, inputs, attempt.scratch)
    receipt = _open_receipt(step, node, condition, source, inputs)
    attempt.receipts.append(receipt)
    attempt.advance(f"{stage}_executing")
    started = time.monotonic()
    output, inherited = _step_output(attempt, step, node, source, script_executor)
    receipt["output_rows"] = output.rows
    _check_output(attempt, step, receipt, source, output)
    attempt.advance(f"{stage}_measuring")
    measured = measure.describe_frame(
        run.dataset,
        output,
        source=source,
        inherited=inherited,
        on_progress=lambda done: attempt.count(f"{stage}_measuring", done),
    )
    if step.get("consumer"):
        receipt["consumer_check"] = pipeline_execution.check_consumer(
            measured["intent_report"], step["consumer"]
        )
    receipt.update(
        state="completed",
        output_fingerprint=measured["fingerprint"],
        seconds=round(time.monotonic() - started, 3),
        checks=step.get("checks", {}),
        completed_at=timezone.now().isoformat(),
    )
    if run.mode == "preview":
        receipt["sample"] = pipeline_execution.bounded_sample(output)
    return output, measured


def _step_output(attempt, step, node, source, script_executor):
    """The step's output, and the lineage keys that the rows of its new parts inherit.

    A step that declares ``batch_rows`` treats each row alone, so it reads its source one part
    at a time. A part that it has read for an earlier version of the dataset gives the parts
    which that version holds."""
    units = {"": source}
    if attempt.files and step.get("batch_rows") and source.rows:
        units = _units(attempt, step, source)
    for earlier in (frames.computed(attempt.run.dataset, units), {}):
        output, inherited = _compute(attempt, step, node, units, earlier, script_executor)
        # Everything is computed again when a column has another type now, since a stored value
        # does not tell which one the script gave, or when two rows have one number, which two
        # versions can give to the rows that the step adds.
        kept = sum(part.rows for part in output.parts if part.kept)
        if kept == sum(frame.rows for frame in earlier.values()) and (
            len(units) == 1 or not store.repeats_source_row(output)
        ):
            return output, inherited
    raise ValueError("The source has ambiguous row identities. Select an earlier intact version.")


# The code that makes rows of a script's reply: a change to it computes every part again.
_CODE = [
    store.file_sha256(Path(module.__file__))
    for module in (lineage, partition, pipeline_execution, pipeline_runner, store)
]


def _units(attempt, step, source) -> dict[str, store.Frame]:
    """Each part of the source, by a name for all that the rows computed from it depend on."""
    others = {other["entrypoint"] for other in attempt.steps} - {step["entrypoint"]}
    files = {
        name: text
        for name, text in attempt.files.items()
        if name not in others and name != "manifest.json"
    }
    # The script of another step counts once this step's code names it.
    if any(PurePosixPath(name).stem in text for name in others for text in files.values()):
        files = attempt.files
    declared = ("entrypoint", "io", "batch_rows", "input_schema", "output_schema")
    recipe = workbench.digest(
        [
            _CODE,
            attempt.run.pipeline.package.manifest["runtime"],
            files,
            {name: step.get(name) for name in declared},
            attempt.run.specification["parameters"],
            sorted(attempt.group_by),
        ]
    )
    return {
        workbench.digest([recipe, frames.identity(part)]): store.Frame((part,))
        for part in source.parts
        if part.rows
    }


def _compute(attempt, step, node, units, earlier, script_executor):
    """The output of every unit in their order: the one in ``earlier``, or the script's."""
    receipt = attempt.receipts[-1]
    missing = {origin: _intact(unit) for origin, unit in units.items() if origin not in earlier}
    receipt["rows_computed"] = sum(unit.rows for unit in missing.values())
    receipt["rows_reused"] = receipt["input_rows"] - receipt["rows_computed"]
    size = step.get("batch_rows") or max(receipt["input_rows"], 1)
    batches = sum(max(1, -(-unit.rows // size)) for unit in missing.values())
    receipt["batches"] = {"completed": 0, "total": batches}
    taken = [*units.values(), *earlier.values()]
    identities = pipeline_execution.Identities(node["step"], taken)
    inherited = []

    def pieces():
        for origin in units:
            if origin in earlier:
                yield earlier[origin]
                continue
            parents = pipeline_execution.Parents(missing[origin], attempt.group_by)
            records = _step_rows(attempt, step, node, missing[origin], script_executor)
            counted = _counted(attempt, step, records)
            yield pipeline_execution.carry(counted, parents, inherited, identities)

    written = store.write_pieces(
        attempt.scratch, pieces(), empty=pipeline_execution.declared_columns(step)
    )
    parts = [
        replace(part, origin=origin)
        for origin, frame in zip(units, written, strict=True)
        for part in frame.parts
    ]
    return store.Frame(tuple(parts)), inherited


def _check_output(attempt, step, receipt, source, output):
    results = receipt["check_results"] = pipeline_execution.check_counts(
        step.get("checks", {}),
        receipt["output_rows"],
        receipt["input_rows"],
        preview=attempt.run.mode == "preview",
    )
    attempt.advance(f"step_{receipt['index'] + 1}_checking_rows")
    if results["failed"]:
        raise ValueError(
            f"Step {receipt['step_id']} row checks failed: {json.dumps(results['failed'])}."
        )
    # A package compiled from a transform spec is checked against the spec it states.
    compiled = transform_checks.plan(attempt.files) if attempt.files else None
    if compiled:
        receipt["preparation"] = transform_checks.verify(compiled, source, output)
        if failed := receipt["preparation"]["failed"]:
            raise ValueError(" ".join(item["detail"] for item in failed))


def _open_receipt(step, node, condition, source, inputs) -> dict:
    return {
        "index": node["step"],
        "name": step.get("name", step.get("operation", "Transformation")),
        "state": "running",
        "input_fingerprint": source.fingerprint,
        "input_rows": source.rows,
        "started_at": timezone.now().isoformat(),
        "step_id": node["id"],
        "input_step": node["input"],
        "input_steps": node["inputs"],
        "inputs": [
            {"step": identity, "fingerprint": frame.fingerprint, "rows": frame.rows}
            for identity, frame in zip(node["inputs"], inputs, strict=True)
        ],
        **(
            {"condition": condition["expression"], "condition_evidence": condition}
            if condition
            else {}
        ),
    }


def _step_rows(attempt, step, node, source, script_executor):
    """The rows the step's script writes, or the ones an external import brought."""
    run = attempt.run
    if attempt.files is None:
        return pipeline_execution.external_rows(
            store.iter_rows(frames.of(run.artifact))
            if run.artifact_id
            else run.specification["rows"]
        )
    if violation := pipeline_execution.contract_violation(source, step.get("input_schema", {})):
        raise ValueError(violation)
    records = script_executor(
        run,
        node["step"],
        source,
        attempt.scratch,
        step,
        attempt.files,
        lambda: attempt.report(f"step_{node['step'] + 1}_executing", beat=True),
    )
    return pipeline_packages.check_rows(
        pipeline_execution.external_rows(records), step.get("output_schema", {})
    )


def _counted(attempt, step, records):
    # The script's rows arrive once its sandbox run ended: writing them is a stage, unless
    # the script runs again for the next part.
    stage = "executing" if step.get("batch_rows") else "writing"
    index = attempt.receipts[-1]["index"] + 1
    for done, row in enumerate(records):
        if done % measure.PROGRESS_ROWS == 0:
            attempt.count(f"step_{index}_{stage}", done)
        yield row


def _finish_preview(attempt):
    run = attempt.run
    with transaction.atomic():
        Dataset.objects.select_for_update().get(pk=run.dataset_id)
        # Raising here would roll back the cancellation a refused report just saved.
        if not attempt.report("completed"):
            return
        if attempt.held().update(
            state="completed", lease_until=None, result=run.result, updated_at=timezone.now()
        ):
            Dataset.objects.filter(pk=run.dataset_id).update(
                state=Dataset.State.IDLE, updated_at=timezone.now()
            )


def _publish(attempt, outputs):
    """Every step's cell, the run and the dataset's active version, in one transaction.
    Locks are taken binding first, then dataset, then run."""
    run = attempt.run
    attempt.advance("publishing")
    with transaction.atomic():
        binding = None
        if run.binding_id:
            binding = DatasetPipelineBinding.objects.select_for_update().get(pk=run.binding_id)
        dataset = Dataset.objects.select_for_update().get(pk=run.dataset_id)
        if (dataset.intent, dataset.capability_id) != attempt.pinned:
            raise ValueError(
                "The dataset settings changed during publication. Run the pinned recipe again."
            )
        current = DatasetPipelineRun.objects.select_for_update().get(pk=run.pk)
        authorize_execution(current)
        if current.state != "running" or current.attempt != run.attempt:
            return
        cell = _create_cells(attempt, dataset, outputs)
        attempt.report("completed")
        DatasetPipelineRun.objects.filter(pk=run.pk).update(
            state="completed",
            output=cell,
            result={
                **run.result,
                "rows": cell.rows,
                "seconds": round(time.monotonic() - attempt.started, 3),
            },
            lease_until=None,
            updated_at=timezone.now(),
        )
        Dataset.objects.filter(pk=dataset.pk).update(
            active=cell,
            state=Dataset.State.IDLE,
            error="",
            updated_at=timezone.now(),
            **declared_intent(dataset, attempt.steps[-1].get("consumer")),
        )
        activity.prepared(dataset)
        if binding:
            binding.checkpoint = run.specification["binding_checkpoint"]
            binding.error = ""
            binding.save(update_fields=["checkpoint", "error", "updated_at"])
        transaction.on_commit(lambda: events.publish(dataset.pk, {"type": "dataset_changed"}))


def _create_cells(attempt, dataset, outputs) -> Cell:
    """One cell for each step, each linked to the cells it read. Returns the last."""
    run = attempt.run
    position = (dataset.cells.aggregate(n=Max("position"))["n"] or 0) + 1
    cells = {"source": str(run.source_id)}
    for step, receipt, (output, measured) in zip(
        attempt.steps, attempt.receipts, outputs, strict=True
    ):
        receipt["input_cells"] = [cells[identity] for identity in receipt["input_steps"]]
        for parent in receipt["inputs"]:
            parent["cell"] = cells[parent["step"]]
        cell = Cell.objects.create(
            published_at=timezone.now(),
            dataset=dataset,
            position=position + receipt["index"],
            title=receipt["name"],
            input_fingerprint=receipt["input_fingerprint"],
            script=attempt.files[step["entrypoint"]] if attempt.files else "",
            note=run.specification["provenance"][:512],
            created_by=run.created_by,
        )
        frames.save(cell, output)
        report = {
            "kind": "pipeline" if run.pipeline_id else "external",
            "status": "accepted",
            "source_cell": str(run.source_id),
            "run": str(run.pk),
            "step": receipt["index"],
            "pipeline": str(run.pipeline_id) if run.pipeline_id else None,
            "execution": "isolated_container" if attempt.files else "external_attributed",
            **receipt,
        }
        Cell.objects.filter(pk=cell.pk).update(**measured, review=report)
        cell.refresh_from_db()
        receipt["output_cell"] = str(cell.pk)
        cells[receipt["step_id"]] = str(cell.pk)
    return cell


def declared_intent(dataset, consumer) -> dict:
    """The intent a published consumer states, for a dataset no person has given one."""
    if consumer not in workbench.CONSUMER_INTENTS or dataset.intent != Dataset.Intent.PENDING:
        return {}
    if dataset.frozen_before >= 0:
        return {}
    intent, train_format = workbench.CONSUMER_INTENTS[consumer]
    return {"intent": intent, "train_format": train_format}
