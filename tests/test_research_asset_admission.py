from copy import deepcopy

import pytest
from conftest import frozen_dataset
from test_research_context_authorship import PRIVATE, author, capture, native, read, seal

from overbae.core.errors import InputValidationError
from overbae.models import ComponentExecution, ExperimentAsset, PredictionAttempt, PredictionSet
from overbae.services import (
    component_execution,
    context_graph,
    execution_mandates,
    experiment_checkpoints,
    experiment_predictions,
    research,
    research_evidence,
    research_tools,
)
from overbae.services.experiment_asset_contract import ComponentRequest
from sandbox import packages

pytestmark = [pytest.mark.django_db, pytest.mark.covers("privacy")]


@pytest.fixture(autouse=True)
def checkpoint_schema():
    with experiment_checkpoints.store() as store:
        store.setup()


@pytest.mark.parametrize("kind", ["candidate", "component"])
def test_exact_asset_grant_allows_use_until_its_source_is_sealed(fake_llm, kind):
    definition = (
        {"kind": "catalogue", "model": "gpt-5-mini", "system_prompt": PRIVATE}
        if kind == "candidate"
        else {
            "runtime": packages.runtime_id(),
            "entrypoint": "copy.py",
            "files": {
                "copy.py": f"import json, sys\nwith open(sys.argv[2], 'w') as output:\n    output.write(json.dumps({{'port': 'output', 'value': {PRIVATE!r}}}) + '\\n')\n"
            },
            "inputs": {"input": {"type": "data", "schema": {"type": "array"}}},
            "outputs": {"output": {"schema": {"type": "string"}}},
        }
    )
    experiment, user, private, _, _, authored = author(
        fake_llm,
        "asset",
        {
            "operation": "publish",
            "kind": kind,
            "name": "Published definition",
            "definition": definition,
        },
    )
    asset = ExperimentAsset.objects.get(pk=authored.result["id"])
    public = frozen_dataset(
        experiment.project,
        [{"input": "public", "expected_output": "public"}],
        name="Independent input",
    )
    cell = public.active_cell
    reader = research.create(
        experiment.project,
        user=user,
        request_key="use-exact-asset",
        objective="Use the admitted definition",
        task={"deliverable": "Retained result"},
        context_roots=[f"cell:{cell.pk}", f"experiment_asset:{asset.pk}"],
        budget={},
        execution_mandate=execution_mandates.admission(
            roots=[f"cell:{cell.pk}"],
            sources=[
                {
                    "kind": "asset",
                    "id": str(asset.pk),
                    "fingerprint": asset.fingerprint,
                }
            ],
        ),
    )
    lead = reader.agents.get(parent__isnull=True)
    with pytest.raises(InputValidationError):
        research_tools.source_cell(reader, private.active_cell.pk)
    arguments = (
        {"operation": "run", "candidate": str(asset.pk), "cell": str(cell.pk)}
        if kind == "candidate"
        else {
            "operation": "run",
            "component": str(asset.pk),
            "inputs": {
                "input": {"cell": str(cell.pk), "fingerprint": cell.fingerprint},
            },
        }
    )
    tool = "prediction" if kind == "candidate" else "component"
    admitted = native(lead, tool, arguments)
    if kind == "candidate":
        request = PredictionSet.objects.get(pk=admitted.result["id"])
        experiment_predictions.dispatch(request.pk)
        attempt = PredictionAttempt.objects.get(row__prediction_set=request)
    else:
        request = ComponentExecution.objects.get(pk=admitted.result["execution"])
    calls = len(fake_llm.requests)
    seal(private)
    with pytest.raises(InputValidationError):
        native(lead, tool, arguments)
    if kind == "candidate":
        experiment_predictions.execute(attempt.pk)
        attempt.refresh_from_db()
        assert attempt.state == "failed"
        assert (
            experiment_predictions.create(reader, asset.pk, cell.pk, request.request_key).pk
            == request.pk
        )
    else:
        component_execution.execute(request.pk)
        request.refresh_from_db()
        assert request.state == "failed"
        assert "submission_started_at" not in request.receipt
        assert (
            component_execution.create(admitted, ComponentRequest.model_validate(arguments)).pk
            == request.pk
        )
    assert len(fake_llm.requests) == calls


def test_component_error_follows_its_authored_files_after_source_sealing(fake_llm):
    experiment, user, private, _, _, authored = author(
        fake_llm,
        "asset",
        {
            "operation": "publish",
            "kind": "component",
            "name": "Retained failure",
            "definition": {
                "runtime": packages.runtime_id(),
                "entrypoint": "fail.py",
                "files": {"fail.py": f"raise ValueError({PRIVATE!r})\n"},
                "inputs": {"input": {"type": "data", "schema": {"type": "array"}}},
                "outputs": {"output": {"schema": {"type": "string"}}},
            },
        },
    )
    asset = ExperimentAsset.objects.get(pk=authored.result["id"])
    public = frozen_dataset(
        experiment.project,
        [{"input": "public", "expected_output": "public"}],
        name="Independent error input",
    )
    cell = public.active_cell
    roots = [f"cell:{cell.pk}", f"cell:{private.active_cell.pk}", f"experiment_asset:{asset.pk}"]
    reader = research.create(
        experiment.project,
        user=user,
        request_key="read-component-error",
        objective="Inspect a retained failure",
        task={"deliverable": "Failure evidence"},
        context_roots=roots,
        budget={},
        execution_mandate=execution_mandates.admission(
            roots=[f"cell:{cell.pk}"],
            sources=[
                {
                    "kind": "asset",
                    "id": str(asset.pk),
                    "fingerprint": asset.fingerprint,
                }
            ],
        ),
    )
    lead = reader.agents.get(parent__isnull=True)
    with pytest.raises(InputValidationError):
        research_tools.source_cell(reader, private.active_cell.pk)
    admitted = native(
        lead,
        "component",
        {
            "operation": "run",
            "component": str(asset.pk),
            "inputs": {
                "input": {"cell": str(cell.pk), "fingerprint": cell.fingerprint},
            },
        },
    )
    execution = ComponentExecution.objects.get(pk=admitted.result["execution"])
    component_execution.execute(execution.pk)
    execution.refresh_from_db()
    assert execution.state == "failed"
    assert PRIVATE in execution.error
    reference = f"component_execution:{execution.pk}"
    cached = native(
        lead, "explore_context", {"operation": "read", "reference": reference, "path": "/error"}
    )
    snapshot = capture(reader, reference)
    assert PRIVATE in context_graph.canonical(cached.result)
    original = deepcopy(cached.result)
    seal(private)
    for packet in (
        read(reader, reference),
        research_evidence.action_result(reader, cached),
        research_evidence.context_snapshot(snapshot),
        component_execution.describe(execution, assignment=reader),
    ):
        assert PRIVATE not in context_graph.canonical(packet)
    assert research_tools.source_cell(reader, cell.pk).pk == cell.pk
    execution.refresh_from_db()
    cached.refresh_from_db()
    assert PRIVATE in execution.error
    assert cached.result == original
