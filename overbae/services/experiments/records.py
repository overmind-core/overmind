"""Experiments as records: create, rename, delete, save a revision, and the event log."""

import hashlib
import json
import uuid

from django.db import IntegrityError, transaction
from django.db.models import F, Max
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import (
    AssistantThread,
    Cell,
    Experiment,
    ExperimentEvent,
    ExperimentRevision,
    ExperimentRun,
    ExperimentStep,
)
from overbae.services.datasets import events
from overbae.services.experiments import document as flow
from overbae.services.experiments.stages import data_value

NAME_CHARS = 255


def channel(experiment_id) -> str:
    return f"experiment:{experiment_id}"


def changed(experiment_id, kind: str) -> None:
    """Tell open pages to read the experiment again, once the change is committed."""
    transaction.on_commit(lambda: events.publish_to(channel(experiment_id), {"type": kind}))


def log(experiment: Experiment, kind: str, payload: dict, *, run=None) -> ExperimentEvent:
    """Append to the experiment's event log. The experiment row lock orders appends."""
    with transaction.atomic():
        Experiment.objects.select_for_update().filter(pk=experiment.pk).exists()
        last = experiment.events.aggregate(last=Max("sequence"))["last"] or 0
        event = ExperimentEvent.objects.create(
            experiment=experiment, run=run, sequence=last + 1, kind=kind, payload=payload
        )
        Experiment.objects.filter(pk=experiment.pk).update(updated_at=timezone.now())
        changed(experiment.pk, "experiment")
    return event


def data_stages(project, cells) -> dict:
    """A first flow with a Data stage for each attached dataset version."""
    found = {
        str(cell.pk): cell
        for cell in Cell.objects.select_related("dataset").filter(
            dataset__project=project, pk__in=cells
        )
    }
    if len(found) != len(set(map(str, cells))):
        raise InputValidationError("A referenced dataset version is not in this project.")
    nodes = [
        {
            "id": f"data_{index}",
            "kind": "data",
            "title": found[str(cell)].dataset.name[:120],
            "settings": {"cell": str(cell)},
        }
        for index, cell in enumerate(dict.fromkeys(map(str, cells)), 1)
    ]
    return {"nodes": nodes}


def pinned_datasets(project, document: dict) -> list[dict]:
    """The dataset versions the flow's stages pin, as a data port carries them."""
    ids = set(_cells(document))
    cells = Cell.objects.select_related("dataset").filter(dataset__project=project, pk__in=ids)
    return [data_value(cell) for cell in cells]


def dataset_links(project_id) -> dict[str, dict]:
    """For each dataset of the project: the experiment whose run made it and the live
    experiments whose newest revision reads it, newest first."""
    live = Experiment.objects.filter(project=project_id, deleted_at=None)
    names = dict(live.values_list("pk", "name"))
    links: dict[str, dict] = {}

    steps = (
        ExperimentStep.objects.filter(
            run__experiment__in=live, state=ExperimentStep.State.COMPLETED
        )
        .order_by("started_at")
        .values_list("outputs", "run__experiment_id", "started_at")
    )
    outputs = [
        (value["cell"], experiment, started)
        for found, experiment, started in steps
        for value in (found or {}).values()
        if isinstance(value, dict) and value.get("cell")
    ]
    cells = {
        str(pk): (dataset, created)
        for pk, dataset, created in Cell.objects.filter(
            pk__in={cell for cell, _, _ in outputs}
        ).values_list("pk", "dataset_id", "created_at")
    }
    for cell, experiment, started in outputs:
        dataset, created = cells.get(cell, (None, None))
        # A stage made the version when it appeared during the stage; a Data stage only reads.
        if dataset is not None and started is not None and created >= started:
            entry = links.setdefault(str(dataset), {"made_by": None, "used_in": []})
            entry["made_by"] = {"experiment": str(experiment), "name": names[experiment]}
    revisions = ExperimentRevision.objects.filter(
        experiment__in=live, number=F("experiment__version")
    ).order_by("-experiment__updated_at")
    pins = [(revision.experiment_id, _cells(revision.document)) for revision in revisions]
    owner = dict(
        Cell.objects.filter(pk__in={c for _, cells in pins for c in cells}).values_list(
            "pk", "dataset_id"
        )
    )
    for experiment, cells in pins:
        for dataset in dict.fromkeys(str(owner[c]) for c in cells if c in owner):
            entry = links.setdefault(dataset, {"made_by": None, "used_in": []})
            entry["used_in"].append({"experiment": str(experiment), "name": names[experiment]})
    return links


def _cells(document: dict) -> list[uuid.UUID]:
    found = []
    for node in document.get("nodes") or []:
        try:
            found.append(uuid.UUID(str((node.get("settings") or {}).get("cell"))))
        except ValueError:
            continue
    return found


def fingerprint(value) -> str:
    """Canonical JSON's digest: unlike ``==``, it tells ``true`` from ``1``."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def create(project, user, *, name="", objective="", request_key="", document=None) -> Experiment:
    """A new experiment and its conversation. The same request key with the same request
    returns the first one; with a different request it is refused."""
    asked = fingerprint({"name": name, "objective": objective, "document": document})
    if not name.strip() and objective.strip():
        name = objective.strip().splitlines()[0]
    name = name.strip()[:NAME_CHARS] or "New experiment"
    if request_key:
        prior = Experiment.objects.filter(project=project, request_key=request_key).first()
        if prior is not None:
            return _replayed(prior, asked)
    try:
        with transaction.atomic():
            experiment = Experiment.objects.create(
                project=project,
                name=name,
                objective=objective,
                created_by=user,
                request_key=request_key,
                request_fingerprint=asked if request_key else "",
            )
            AssistantThread.objects.create(project=project, experiment=experiment)
            if document is not None:
                revise(experiment, user, document=document, expected_version=0)
    except IntegrityError:
        return _replayed(Experiment.objects.get(project=project, request_key=request_key), asked)
    return experiment


def _replayed(prior: Experiment, asked: str) -> Experiment:
    if prior.request_fingerprint != asked:
        raise InputValidationError("This request key identifies a different experiment.")
    return prior


def rename(experiment: Experiment, name: str) -> Experiment:
    name = name.strip()[:NAME_CHARS]
    if not name:
        raise InputValidationError("Enter a name.")
    Experiment.objects.filter(pk=experiment.pk).update(name=name, updated_at=timezone.now())
    experiment.refresh_from_db()
    changed(experiment.pk, "experiment")
    return experiment


def delete(experiment: Experiment) -> None:
    """Soft delete. Runs still moving are stopped first, so nothing works unseen."""
    from overbae.services.experiments import runs  # lazy: runs imports this module

    with transaction.atomic():
        # A run that starts holds this lock: it is either seen here or sees the deletion.
        Experiment.objects.select_for_update().filter(pk=experiment.pk).exists()
        for run in experiment.runs.filter(state=ExperimentRun.State.RUNNING, parent=None):
            runs.stop(run)
        Experiment.objects.filter(pk=experiment.pk).update(deleted_at=timezone.now())
        experiment.triggers.filter(deleted_at=None).update(deleted_at=timezone.now())
        # Lazy: the tasks package imports the services.
        from overbae.tasks.assistant import forget_workspace_data

        # The conversation's files in the workspace go with the experiment.
        project, conversation = str(experiment.project_id), experiment.assistant_thread.pk.hex
        transaction.on_commit(lambda: forget_workspace_data.delay(project, [], [conversation]))


def revise(
    experiment: Experiment, user, *, document, expected_version: int, request_key=""
) -> ExperimentRevision:
    """Save the document as the next revision. ``expected_version`` is the revision the
    editor started from: a save over a newer one is refused, so neither the user nor the
    agent overwrites the other's change unseen."""
    normalized = flow.normalize(document)
    with transaction.atomic():
        held = Experiment.objects.select_for_update().get(pk=experiment.pk)
        if request_key:
            prior = held.revisions.filter(request_key=request_key).first()
            if prior is not None:
                if fingerprint(prior.document) != fingerprint(normalized):
                    raise InputValidationError("This request key identifies a different save.")
                return prior
        if held.version != expected_version:
            raise InputValidationError(
                f"Revision {held.version} was saved after revision {expected_version}. "
                "Load the latest revision and apply the change again."
            )
        revision = ExperimentRevision.objects.create(
            experiment=held,
            number=held.version + 1,
            document=normalized,
            created_by=user,
            request_key=request_key,
        )
        Experiment.objects.filter(pk=held.pk).update(version=revision.number)
        log(held, "revision", {"number": revision.number, "user": getattr(user, "pk", None)})
    experiment.refresh_from_db()
    return revision


def revision(experiment: Experiment, number: int | None = None) -> ExperimentRevision | None:
    found = experiment.revisions.all()
    if number is not None:
        return found.filter(number=number).first()
    return found.filter(number=experiment.version).first()


def current(experiment: Experiment) -> dict:
    """The newest document, or an empty one before the first save."""
    latest = revision(experiment)
    return latest.document if latest else flow.EMPTY
