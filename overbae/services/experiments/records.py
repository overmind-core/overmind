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
from overbae.services.datasets import events, partition_plans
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


def pinned_holdouts(document: dict, settings: dict | None = None) -> dict[str, str]:
    """The Data stages that pin a final holdout, by stage id: from the saved settings, or
    from a run's resolved ``settings``."""
    pins = {}
    for node in document["nodes"]:
        if node["kind"] == "data":
            cell = (settings or {}).get(node["id"], node["settings"]).get("cell")
            if isinstance(cell, str) and (found := _uuids([cell])):
                pins[node["id"]] = str(found[0])
    sealed = set(map(str, partition_plans.sealed(pins.values())))
    return {node: cell for node, cell in pins.items() if cell in sealed}


def run_tree(roots) -> list:
    """The runs and every child run their stages started, at any depth: a child run of
    another experiment's flow is still this work's."""
    found, frontier = [], list(roots)
    while frontier:
        found += frontier
        frontier = list(
            ExperimentRun.objects.filter(parent__run__in=frontier).values_list("pk", flat=True)
        )
    return found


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


def create(
    project, user, *, name="", objective="", request_key="", document=None, agent=False
) -> Experiment:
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
                revise(experiment, user, document=document, expected_version=0, agent=agent)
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


def kernel(experiment: Experiment) -> str:
    """Coding agents' kernel and folder in the experiment's workspace, apart from its own
    agent's."""
    return uuid.uuid5(experiment.assistant_thread.pk, "mcp").hex


def write_notes(experiment: Experiment, notes: str) -> Experiment:
    Experiment.objects.filter(pk=experiment.pk).update(notes=notes[:20_000])
    log(experiment, "notes", {"chars": len(notes)})
    experiment.refresh_from_db()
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

        # The agent's and coding agents' files in the workspace go with the experiment.
        project = str(experiment.project_id)
        conversations = [experiment.assistant_thread.pk.hex, kernel(experiment)]
        transaction.on_commit(lambda: forget_workspace_data.delay(project, [], conversations))
    # Lazy: the assistant imports this module. Its turn stops and its queued notices go.
    from overbae.services.assistant import turn

    turn.stop(experiment.assistant_thread)


class ProtectedSettingError(InputValidationError):
    """The agent's save changes a setting a person set; it was kept as a proposal."""


def revise(
    experiment: Experiment,
    user,
    *,
    document,
    expected_version: int,
    request_key="",
    agent=False,
    note="",
    restored_from=None,
) -> ExperimentRevision:
    """Save the document as the next revision. ``expected_version`` is the revision the
    editor started from: a save over a newer one is refused, so neither the user nor the
    agent overwrites the other's change unseen. A person's save marks the settings they set
    as protected; the agent's save that changes one is kept as a proposal instead."""
    normalized = flow.normalize(document)
    with transaction.atomic():
        held = Experiment.objects.select_for_update().get(pk=experiment.pk)
        if request_key:
            prior = held.revisions.filter(request_key=request_key).first()
            if prior is not None:
                if fingerprint(_unmarked(prior.document)) != fingerprint(_unmarked(normalized)):
                    raise InputValidationError("This request key identifies a different save.")
                return prior
        flow.holdout(normalized, pinned_holdouts(normalized))
        if held.version != expected_version:
            raise InputValidationError(
                f"Revision {held.version} was saved after revision {expected_version}. "
                "Load the latest revision and apply the change again."
            )
        base = current(held)
        changes = _protect(base, normalized, agent=agent)
        if not changes:
            revision = ExperimentRevision.objects.create(
                experiment=held,
                number=held.version + 1,
                document=normalized,
                created_by=user,
                request_key=request_key,
                note=note[:500],
                restored_from=restored_from,
            )
            Experiment.objects.filter(pk=held.pk).update(version=revision.number)
            log(held, "revision", {"number": revision.number, "user": getattr(user, "pk", None)})
    if changes:
        # A retried refused save is the same proposal, not another one.
        if not any(p.payload["document"] == normalized for p in _open_proposals(held)):
            log(
                experiment,
                "proposal",
                {"base": held.version, "document": normalized, "changes": changes},
            )
        names = ", ".join(f"{c['title']} {c['key']}" for c in changes[:3])
        raise ProtectedSettingError(
            f"A person set {names}. The change is saved as a proposal they can apply: say what "
            "you propose and why, and wait for them."
        )
    experiment.refresh_from_db()
    return revision


def _unmarked(document: dict) -> dict:
    return {
        **document,
        "nodes": [{k: v for k, v in n.items() if k != "protected"} for n in document["nodes"]],
    }


def _protect(base: dict, document: dict, *, agent: bool) -> list[dict]:
    """Carry each stage's protected settings into ``document``. A person's save protects
    what it set; the agent's save keeps the marks and returns each protected setting it
    changes."""
    before = {node["id"]: node for node in base.get("nodes") or []}
    after = {node["id"] for node in document["nodes"]}
    changes = []
    for node in document["nodes"]:
        old = before.get(node["id"])
        marked = set(old.get("protected") or []) if old else set()
        kept = marked if old and old["kind"] == node["kind"] else set()
        if agent and marked - kept:
            # Another kind under the same id replaces the stage and every setting a person set.
            changes += [_change(old, key, None) for key in sorted(marked)]
        if agent:
            for key in sorted(kept):
                if node["settings"].get(key) != old["settings"].get(key):
                    changes.append(_change(old, key, node["settings"].get(key)))
            node["protected"] = sorted(kept & set(node["settings"]))
        else:
            set_now = {
                key
                for key, value in node["settings"].items()
                if old is None or old["settings"].get(key) != value
            }
            node["protected"] = sorted((kept | set_now) & set(node["settings"]))
    if agent:
        for node_id, old in before.items():
            if node_id not in after:
                changes += [_change(old, key, None) for key in old.get("protected") or []]
    return changes


def _change(node: dict, key: str, value) -> dict:
    return {
        "node": node["id"],
        "title": node["title"],
        "key": key,
        "before": node["settings"].get(key),
        "after": value,
    }


def _open_proposals(experiment: Experiment) -> list:
    """Proposal events no person applied or dismissed, on the newest revision."""
    events = experiment.events.filter(kind__in=["proposal", "proposal_resolved"])
    resolved = {event.payload["proposal"] for event in events if event.kind == "proposal_resolved"}
    return [
        event
        for event in events
        if event.kind == "proposal"
        and event.sequence not in resolved
        and event.payload["base"] == experiment.version
    ]


def proposals(experiment: Experiment) -> list[dict]:
    """The agent's proposals a person has not applied or dismissed, on the newest revision."""
    found = _open_proposals(experiment)
    # A dataset version reads as its dataset's name.
    pinned = {
        str(c["after"] if side else c["before"])
        for event in found
        for c in event.payload["changes"]
        if c["key"] == "cell"
        for side in (0, 1)
    }
    names = {
        str(pk): name
        for pk, name in Cell.objects.filter(
            dataset__project=experiment.project_id, pk__in=_uuids(pinned)
        ).values_list("pk", "dataset__name")
    }
    return [
        {
            "sequence": event.sequence,
            "changes": [
                {
                    **change,
                    "before_label": names.get(str(change["before"])),
                    "after_label": names.get(str(change["after"])),
                }
                for change in event.payload["changes"]
            ],
        }
        for event in found
    ]


def _uuids(values) -> list[uuid.UUID]:
    found = []
    for value in values:
        try:
            found.append(uuid.UUID(value))
        except ValueError:
            continue
    return found


def resolve_proposal(experiment: Experiment, user, sequence: int, *, apply: bool):
    """Apply the agent's proposal as the person's own save, or dismiss it."""
    event = experiment.events.filter(kind="proposal", sequence=sequence).first()
    if event is None or sequence not in {p["sequence"] for p in proposals(experiment)}:
        raise InputValidationError("This proposal was already resolved or the flow changed.")
    if apply:
        revise(
            experiment,
            user,
            document=event.payload["document"],
            expected_version=event.payload["base"],
        )
    log(experiment, "proposal_resolved", {"proposal": sequence, "applied": apply})


def history(experiment: Experiment, *, limit=100) -> list[dict]:
    """The newest revisions first, each with its note and what it changed against the one
    before it."""
    newest = list(
        experiment.revisions.select_related("created_by").order_by("-number")[: limit + 1]
    )
    listed = []
    for index, saved in enumerate(newest[:limit]):
        before = newest[index + 1] if index + 1 < len(newest) else None
        if before is None and saved.number > 1:
            before = experiment.revisions.filter(number=saved.number - 1).first()
        listed.append(
            {
                "number": saved.number,
                "note": saved.note,
                "created_at": saved.created_at,
                "created_by": getattr(saved.created_by, "email", None),
                "restored_from": saved.restored_from,
                "changes": flow.differences(saved.document, before.document if before else None),
            }
        )
    return listed


def restore(
    experiment: Experiment, user, *, number: int, expected_version: int, request_key="", agent=False
):
    """Save an earlier revision's document as the new live revision."""
    earlier = revision(experiment, number)
    if earlier is None:
        raise InputValidationError(f"The experiment has no revision {number}.")
    if number == experiment.version:
        raise InputValidationError(f"Revision {number} is already the live revision.")
    return revise(
        experiment,
        user,
        document=_unmarked(earlier.document),
        expected_version=expected_version,
        request_key=request_key,
        agent=agent,
        note=f"Restored version {number}",
        restored_from=number,
    )


def revision(experiment: Experiment, number: int | None = None) -> ExperimentRevision | None:
    found = experiment.revisions.all()
    if number is not None:
        return found.filter(number=number).first()
    return found.filter(number=experiment.version).first()


def current(experiment: Experiment) -> dict:
    """The newest document, or an empty one before the first save."""
    latest = revision(experiment)
    return latest.document if latest else flow.EMPTY
