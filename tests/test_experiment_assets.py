from copy import deepcopy
from datetime import timedelta

import pytest
from django.utils import timezone
from factories import make_matrix_row
from test_research_team import assignment, invoke, review

from overbae.core.errors import InputValidationError
from overbae.innermind import generation, runs, scoring
from overbae.models import Dataset, EvalSet, PredictionAttempt
from overbae.services import experiment_assets as assets
from overbae.services import (
    experiment_checkpoints,
    experiment_dispatch,
    experiment_engine,
    experiment_scoring,
    research,
    research_experiments,
    research_team,
)
from overbae.services import experiment_predictions as predictions
from overbae.services.datasets import land
from overbae.services.research_contract import Artifact

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("state-machines")]


@pytest.fixture(autouse=True)
def checkpoint_schema():
    with experiment_checkpoints.store() as store:
        store.setup()


def inputs(records=None):
    work, _ = assignment()
    data = Dataset.objects.create(project=work.project, name="Prediction inputs", intent="train")
    land.land_rows(
        data,
        records
        or [
            {"input": "Say one", "expected_output": "one"},
            {"input": "Say two", "expected_output": "two"},
        ],
    )
    data.refresh_from_db()
    candidate = assets.publish(
        work.project,
        work.created_by,
        kind="candidate",
        name="Baseline",
        specification={"kind": "catalogue", "model": "openai/gpt-5-mini"},
        request_key="candidate",
    )
    return work, data.active_cell, candidate


def drain(prediction_set):
    for _ in range(10):
        predictions.dispatch(prediction_set.pk)
        attempts = list(
            PredictionAttempt.objects.filter(row__prediction_set=prediction_set, state="queued")
        )
        if not attempts:
            break
        for attempt in attempts:
            predictions.execute(attempt.pk)
    prediction_set.refresh_from_db()


def suite(work, source="def evaluate(span):\n    return 1.0\n", key="suite"):
    metric = make_matrix_row(work.project, type="deterministic", source=source)
    tests = EvalSet.objects.create(project=work.project, name=key)
    tests.rows.add(metric)
    return (
        assets.publish(
            work.project,
            work.created_by,
            kind="suite",
            name=key,
            specification={"eval_set": str(tests.pk), "minimum_score": 0.8},
            request_key=key,
        ),
        tests,
        metric,
    )


def test_prediction_without_scorers_and_two_suite_revisions_rescore_retained_outputs(fake_llm):
    fake_llm.on(lambda _: True, "retained prediction")
    work, cell, candidate = inputs()
    result = predictions.create(work, candidate.pk, cell.pk, "predictions")
    drain(result)
    assert result.state == "completed", list(result.rows.values("state", "error"))
    calls = len(fake_llm.requests)
    assert calls == 2
    first, tests, metric = suite(work)
    metric.source = "def evaluate(span):\n    return 0.0\n"
    metric.save(update_fields=["source"])
    same = assets.publish(
        work.project,
        work.created_by,
        kind="suite",
        name="suite",
        specification={"eval_set": str(tests.pk), "minimum_score": 0.8},
        request_key="suite",
    )
    assert same.pk == first.pk
    second = assets.publish(
        work.project,
        work.created_by,
        kind="suite",
        name="Stricter",
        specification={"eval_set": str(tests.pk), "minimum_score": 0.8},
        request_key="suite-two",
        parent=first.pk,
    )
    for definition, expected in ((first, 1.0), (second, 0.0)):
        evaluation = experiment_scoring.create(
            work, result.pk, definition.pk, f"evaluate:{definition.pk}"
        )
        assert runs.start(evaluation.run_id) == "score"
        assert runs.score(evaluation.run_id, runs.hand_to_scoring(evaluation.run_id))
        evaluation.run.refresh_from_db()
        assert evaluation.run.summary["score"] == expected
        assert experiment_scoring.describe(evaluation)["accepted"] is (expected == 1.0)
    assert len(fake_llm.requests) == calls


def test_prediction_duplicate_delivery_and_unknown_deadline_never_replays(fake_llm):
    work, cell, candidate = inputs()
    result = predictions.create(work, candidate.pk, cell.pk, "predictions")
    attempt, stalled = list(
        PredictionAttempt.objects.filter(row__prediction_set=result).order_by("row__index")
    )
    predictions.execute(attempt.pk)
    predictions.execute(attempt.pk)
    assert len(fake_llm.requests) == 1
    PredictionAttempt.objects.filter(pk=stalled.pk).update(
        state="running", expires_at=timezone.now() - timedelta(seconds=1)
    )
    predictions.dispatch(result.pk)
    result.refresh_from_db()
    assert result.state == "failed"
    with pytest.raises(InputValidationError, match="Unconfirmed"):
        predictions.resume(result)
    assert len(fake_llm.requests) == 1


def test_prediction_reference_is_removed_from_all_transcript_representations():
    import json

    messages = [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "SECRET_REFERENCE"},
    ]
    work, cell, candidate = inputs(
        [{"input": json.dumps(messages), "expected_output": "SECRET_REFERENCE"}]
    )
    result = predictions.create(work, candidate.pk, cell.pk, "predictions")
    assert "SECRET_REFERENCE" not in str(result.rows.get().input)


def test_scoring_persists_finished_rows_and_fences_replaced_attempt():
    work, cell, _ = inputs()
    metric = make_matrix_row(
        work.project, type="deterministic", source="def evaluate(span):\n    return 1.0\n"
    )
    run = runs.create_run(cell=cell, mode="provided", matrix=[metric.snapshot()])
    runs.provide_outputs(run, {0: ("one", ""), 1: ("two", "")})
    runs.start(run.pk)
    old = runs.hand_to_scoring(run.pk)
    assert generation.begin_scoring(run.pk, old)
    row = run.rows.get(row_index=0)
    scoring.settle(run.pk, old, row.pk, score=1, metrics={})
    type(run).objects.filter(pk=run.pk).update(
        scoring_expires_at=timezone.now() - timedelta(seconds=1)
    )
    tokens = []
    generation.dispatch(lambda *args: None, lambda identifier, token: tokens.append(token))
    assert len(tokens) == 1 and tokens[0] != old
    with pytest.raises(scoring.ScoringStoppedError):
        scoring.settle(run.pk, old, run.rows.get(row_index=1).pk, score=0, metrics={})
    assert not runs.fail(run.pk, "late failure", scoring_token=old)
    assert runs.score(run.pk, tokens[0])
    assert run.scores.count() == 2
    assert run.scores.get(run_row=row).score == 1


def test_assets_reject_unsupported_model_or_hidden_parameter_noops():
    work, _, candidate = inputs()
    for definition in (
        {"kind": "catalogue", "model": "jev-1.13"},
        {"kind": "catalogue", "model": "openai/gpt-5-mini", "parameters": {"temperature": 0.5}},
    ):
        with pytest.raises(InputValidationError):
            assets.publish(
                work.project,
                work.created_by,
                kind="candidate",
                name="Rejected",
                specification=definition,
                request_key="reject",
            )
    changed = deepcopy(candidate.definition)
    changed.pop("runtime")
    changed["system_prompt"] = "changed"
    with pytest.raises(InputValidationError, match="different asset"):
        assets.publish(
            work.project,
            work.created_by,
            kind="candidate",
            name="Baseline",
            specification=changed,
            request_key="candidate",
        )


def test_saved_flow_runs_two_candidates_and_compares_with_no_planning_calls(fake_llm):
    fake_llm.on(lambda _: True, "prediction")
    work, cell, first = inputs()
    second = assets.publish(
        work.project,
        work.created_by,
        kind="candidate",
        name="Prompt variant",
        specification={
            "kind": "catalogue",
            "model": "gpt-5-mini",
            "system_prompt": "Return a concise answer",
        },
        request_key="variant",
    )
    benchmark, _, _ = suite(work)
    experiment = research_experiments.create(
        work.project,
        work.created_by,
        name="Reusable benchmark",
        objective="Compare two frozen candidates",
        cells=[cell.pk],
        request_key="benchmark-flow",
    )
    document = deepcopy(experiment.revisions.get().document)

    def node(identifier, kind, config=None, tool=None):
        return {
            "id": identifier,
            "kind": kind,
            "title": identifier,
            "position": {"x": 0, "y": 0},
            "config": config or {},
            **({"operation": {"tool": tool, "arguments": {"operation": "run"}}} if tool else {}),
        }

    document["nodes"].append(
        node("suite", "suite", {"asset": str(benchmark.pk), "fingerprint": benchmark.fingerprint})
    )
    for key, candidate in (("a", first), ("b", second)):
        document["nodes"].extend(
            [
                node(
                    key, "model", {"asset": str(candidate.pk), "fingerprint": candidate.fingerprint}
                ),
                node(f"predict_{key}", "predict", tool="prediction"),
                node(f"score_{key}", "evaluate", tool="score"),
            ]
        )
        for source, output, target, port in (
            ("data_0", "data", f"predict_{key}", "data"),
            (key, "model", f"predict_{key}", "model"),
            (f"predict_{key}", "predictions", f"score_{key}", "predictions"),
            ("suite", "suite", f"score_{key}", "suite"),
        ):
            document["edges"].append(
                {"source": source, "output": output, "target": target, "input": port}
            )
    document["nodes"].append(
        node("compare", "compare", {"metric": "/report/score", "direction": "maximize"})
    )
    for key in ("a", "b"):
        document["edges"].append(
            {"source": f"score_{key}", "output": "scores", "target": "compare", "input": "scores"}
        )
    document["outputs"] = {
        "selected": {"node": "compare", "port": "model"},
        "comparison": {"node": "compare", "port": "scores"},
    }
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="definition"
    )
    run = experiment_engine.start(
        experiment, work.created_by, revision=2, request_key="run", budget={}
    )
    for _ in range(8):
        experiment_engine.advance(run.pk)
        for prediction_set in run.predictionset_set.all():
            drain(prediction_set)
            for evaluation in prediction_set.evaluations.select_related("run"):
                if evaluation.run.status == "pending":
                    runs.start(evaluation.run_id)
                    runs.score(evaluation.run_id, runs.hand_to_scoring(evaluation.run_id))
        run.refresh_from_db()
        if run.state != "running":
            break
    assert run.state == "completed", (
        run.result,
        list(run.execution.nodes.values("node", "state", "error")),
    )
    selected = run.execution.nodes.get(node="compare").outputs["model"]
    assert selected["asset"] in {str(first.pk), str(second.pk)}
    assert len(fake_llm.requests) == 4


@pytest.mark.parametrize("outcome", ["completed", "uncertain", "cancelled"])
def test_reusable_component_runs_actual_isolated_python_with_named_outputs(outcome):
    import json

    from overbae.models import ComponentExecution
    from overbae.services import component_execution, context_query, research_tools
    from overbae.services.research_contract import Explore

    work, cell, _ = inputs()
    contract = json.loads(
        context_query.contracts(
            Explore(operation="contracts", kind="component", path="/authoring", length=6000)
        )["content"]
    )
    component = assets.publish(
        work.project,
        work.created_by,
        kind="component",
        name="Count inputs",
        request_key="count",
        specification={
            "runtime": contract["runtime"],
            "entrypoint": "count.py",
            "limits": {"memory_mb": 2048},
            "files": {
                "count.py": "import json,sys\nwith open(sys.argv[1]) as f: value=json.loads(next(f))['value']\nwith open(sys.argv[2], 'w') as f: f.write(json.dumps({'port':'count','value':len(value)}))\n"
            },
            "inputs": {"examples": {"type": "data", "schema": {"type": "array"}}},
            "outputs": {"count": {"schema": {"type": "integer", "minimum": 1}}},
        },
    )
    experiment = research_experiments.create(
        work.project,
        work.created_by,
        name="Count",
        objective="Count retained inputs",
        cells=[cell.pk],
        request_key="count-flow",
    )
    document = deepcopy(experiment.revisions.get().document)
    document["nodes"].append(
        {
            "id": "count",
            "kind": "component",
            "title": "Count",
            "position": {"x": 500, "y": 0},
            "config": {"asset": str(component.pk), "fingerprint": component.fingerprint},
            "operation": {"tool": "component", "arguments": {"operation": "run"}},
        }
    )
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "count", "input": "examples"}
    ]
    document["outputs"] = {"count": {"node": "count", "port": "count"}}
    research_experiments.revise(
        experiment, expected_version=1, document=document, request_key="definition"
    )
    parent = research_experiments.start(
        experiment, work.created_by, revision=2, request_key="count", budget={}
    )
    lead = parent.agents.get(parent__isnull=True)
    invoke(lead, "experiment", {"operation": "run", "revision": 2})
    run = experiment_dispatch.owned(parent).get()
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "running"
    execution = ComponentExecution.objects.get(action__agent__assignment=run)
    assert execution.state == "queued"
    if outcome == "uncertain":
        ComponentExecution.objects.filter(pk=execution.pk).update(
            state="running", expires_at=timezone.now() - timedelta(seconds=1)
        )
        component_execution.reconcile(run)
    elif outcome == "cancelled":
        research_tools.stop_work(run)
    component_execution.execute(execution.pk)
    component_execution.execute(execution.pk)
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    execution.refresh_from_db()
    if outcome != "completed":
        assert execution.state == ("unknown" if outcome == "uncertain" else "cancelled")
        assert run.execution.nodes.get(node="count").state == "failed"
        assert not run.artifacts.exists()
        if outcome == "uncertain":
            with pytest.raises(InputValidationError, match="acknowledgements"):
                experiment_engine.retry(run, request_key="do-not-replay-unknown")
        return
    assert run.state == "completed", (run.result, list(run.execution.nodes.values("error")))
    assert run.artifacts.filter(title="count").count() == 1
    artifact = run.artifacts.get(title="count")
    with artifact.file.open("rb") as stream:
        assert stream.read() == b"2"
    experiment_dispatch.reconcile(parent)
    assert research.accessible_artifact(parent, artifact.pk).pk == artifact.pk
    with pytest.raises(InputValidationError, match="approved inputs"):
        research.accessible_artifact(work, artifact.pk)
    retained = research.claim(run.agents.get(parent__isnull=True), "private", "artifact", {})
    unpublished = research.retain(
        retained, Artifact(path="private.txt", title="Private", kind="report"), b"unpublished"
    )
    with pytest.raises(InputValidationError, match="approved inputs"):
        research.accessible_artifact(parent, unpublished.pk)
    original_hash = artifact.sha256
    artifact.sha256 = "f" * 64
    artifact.save(update_fields=["sha256"])
    with pytest.raises(InputValidationError, match="approved inputs"):
        research.accessible_artifact(parent, artifact.pk)
    artifact.sha256, artifact.metadata = original_hash, {"access": "final_data"}
    artifact.save(update_fields=["sha256", "metadata"])
    with pytest.raises(InputValidationError, match="approved inputs"):
        research.accessible_artifact(parent, artifact.pk)
    artifact.metadata = {}
    artifact.save(update_fields=["metadata"])

    receipt = parent.artifacts.get(metadata__flow_run=str(run.pk))
    evaluator = lead.children.get(role="evaluation")
    for exact_output in (False, True):
        reviewed = [receipt, artifact] if exact_output else [receipt]
        handoff = invoke(
            evaluator,
            "finish",
            {
                "outcome": "completed",
                "summary": "Verified retained output bytes",
                "reviewed_artifacts": [str(item.pk) for item in reviewed],
                "verification_verdict": "passed",
                "deliverables": [
                    {
                        "name": "verification",
                        "findings": [
                            {
                                "kind": "observation",
                                "statement": "Checked the retained candidate identities",
                                "evidence": [
                                    {"kind": "artifact", "id": str(item.pk)} for item in reviewed
                                ],
                            }
                        ],
                    }
                ],
            },
        )
        review(lead, evaluator, handoff)
        if exact_output:
            research_team.require_verification(parent, [receipt, artifact])
        else:
            with pytest.raises(InputValidationError, match="independent evaluation"):
                research_team.require_verification(parent, [receipt])
            invoke(
                lead,
                "manage_agent",
                {
                    "agent": str(evaluator.pk),
                    "operation": "resume",
                    "reason": "Verify exact output",
                },
            )
            evaluator.refresh_from_db()


def test_scoring_owner_is_independent_of_reused_prediction_owner(fake_llm):
    from overbae.services import research, research_agent, research_tools

    fake_llm.on(lambda _: True, "retained answer")
    original, cell, candidate = inputs()
    predicted = predictions.create(original, candidate.pk, cell.pk, "predict")
    drain(predicted)
    consumer = research.create(
        original.project,
        user=original.created_by,
        request_key="rescore",
        objective="Rescore retained predictions",
        task={"deliverable": "New benchmark evidence"},
        budget={},
    )
    benchmark, _, _ = suite(original)
    evaluation = experiment_scoring.create(consumer, predicted.pk, benchmark.pk, "rescore")
    assert evaluation.assignment_id == consumer.pk
    research_tools.stop_work(original)
    evaluation.run.refresh_from_db()
    assert evaluation.run.status == "pending"
    assert research_tools.pending_work(consumer)
    observed = research_agent.evidence(consumer.agents.get(parent__isnull=True))
    assert observed["data_work"]["scores"][0]["id"] == str(evaluation.run_id)
    experiment_scoring.reconcile(consumer)
    evaluation.run.refresh_from_db()
    token = evaluation.run.scoring_task_id
    assert token and evaluation.run.status == "running"
    assert runs.score(evaluation.run_id, token)
    assert not research_tools.pending_work(consumer)


def test_capacity_and_lost_delivery_recover_only_owned_prediction_sets(fake_llm, monkeypatch):
    from overbae.tasks.research import predict_row

    fake_llm.on(lambda _: True, "answer")
    work, cell, candidate = inputs(
        [{"input": str(i), "expected_output": "answer"} for i in range(4)]
    )
    deliveries = []
    monkeypatch.setattr(predict_row, "delay", lambda identifier: deliveries.append(identifier))
    sets = [predictions.create(work, candidate.pk, cell.pk, f"set-{i}") for i in range(3)]
    assert sets[2].rows.filter(state="pending").count() == 4
    lost = deliveries.pop()
    for identifier in list(deliveries):
        predictions.execute(identifier)
    PredictionAttempt.objects.filter(pk=lost).update(
        started_at=timezone.now() - timedelta(minutes=2)
    )
    deliveries.clear()
    predictions.reconcile(work)
    assert lost in deliveries
    assert sets[2].rows.filter(state="queued").count() == 4
    for identifier in deliveries:
        predictions.execute(identifier)
    assert all(predictions.get(work.project, item.pk).state == "completed" for item in sets)
    assert len(fake_llm.requests) == 12


def test_scoring_runtime_drift_stops_before_any_new_scores(fake_llm):
    fake_llm.on(lambda _: True, "answer")
    work, cell, candidate = inputs()
    predicted = predictions.create(work, candidate.pk, cell.pk, "predict")
    drain(predicted)
    benchmark, _, _ = suite(work)
    evaluation = experiment_scoring.create(work, predicted.pk, benchmark.pk, "score")
    context = {**evaluation.run.evaluation_context, "runtime": "unavailable-runtime"}
    type(evaluation.run).objects.filter(pk=evaluation.run_id).update(evaluation_context=context)
    experiment_scoring.reconcile(work)
    evaluation.run.refresh_from_db()
    assert not runs.score(evaluation.run_id, evaluation.run.scoring_task_id)
    evaluation.run.refresh_from_db()
    assert evaluation.run.status == "failed"
    assert evaluation.run.scores.count() == 0


def test_late_component_publication_cannot_create_artifacts_after_stop():
    from overbae.services import experiment_components, research
    from overbae.services.experiment_asset_contract import ComponentRequest

    work, _, _ = inputs()
    lead = work.agents.get(parent__isnull=True)
    action = research.claim(lead, "component", "component", {"operation": "run"})
    work.state = "stopping"
    work.save(update_fields=["state"])
    with pytest.raises(InputValidationError, match="publication authority"):
        experiment_components.publish(
            action, None, ComponentRequest(operation="run"), {"a": 1, "b": 2}, {}
        )
    assert not work.artifacts.exists()


def test_candidate_calls_ignore_historical_money_caps_and_keep_missing_cost_unknown(fake_llm):
    from overbae.services import research

    fake_llm.on(lambda _: True, {"content": "answer", "usage": {"cost": None}})
    work, cell, candidate = inputs()
    predicted = predictions.create(work, candidate.pk, cell.pk, "predict")
    drain(predicted)
    entries = work.agents.get(parent__isnull=True).actions.filter(tool="prediction_model")
    assert entries.count() == 2
    assert all(item.cost_usd is None and item.reservation_usd > 0 for item in entries)
    assert all(row.usage["cost_usd"] is None for row in predicted.rows.all())
    assert float(research.allowance(work)["committed_usd"]) > 0
    work.specification["budget"]["max_cost_usd"] = 0
    work.save(update_fields=["specification"])
    continued = predictions.create(work, candidate.pk, cell.pk, "continue")
    drain(continued)
    assert continued.state == "completed"
    assert len(fake_llm.requests) == 4
    assert all(row.usage["cost_usd"] is None for row in continued.rows.all())


def test_asset_api_and_context_graph_preserve_project_scope_and_lineage(fake_llm):
    from rest_framework.test import APIClient

    from overbae.models import ContextEdge, ContextNode
    from overbae.services import context_graph

    fake_llm.on(lambda _: True, "answer")
    work, cell, candidate = inputs()
    other, _ = assignment()
    client = APIClient()
    client.force_authenticate(user=work.created_by)
    reply = client.get(f"/api/experiment-assets/{candidate.pk}/")
    assert reply.status_code == 200
    assert reply.data["fingerprint"] == candidate.fingerprint
    assert (
        client.patch(
            f"/api/experiment-assets/{candidate.pk}/", {"name": "changed"}, format="json"
        ).status_code
        == 405
    )
    client.force_authenticate(user=other.created_by)
    assert client.get(f"/api/experiment-assets/{candidate.pk}/").status_code == 404
    assert (
        client.post(
            "/api/experiment-assets/",
            {
                "project": str(work.project_id),
                "kind": "candidate",
                "name": "Foreign",
                "specification": {"kind": "catalogue", "model": "gpt-5-mini"},
                "request_key": "foreign",
            },
            format="json",
        ).status_code
        == 404
    )
    predicted = predictions.create(work, candidate.pk, cell.pk, "predict")
    drain(predicted)
    context_graph.refresh(
        work.project,
        kinds=["experiment_asset", "prediction_set", "prediction_row", "prediction_attempt"],
    )
    source = ContextNode.objects.get(
        project=work.project, kind="prediction_set", object_id=str(predicted.pk)
    )
    target = ContextNode.objects.get(
        project=work.project, kind="experiment_asset", object_id=str(candidate.pk)
    )
    assert (
        ContextEdge.objects.filter(source=source, target=target).exists()
        or ContextEdge.objects.filter(source=target, target=source).exists()
    )
    assert not ContextNode.objects.filter(
        project=other.project, object_id=str(predicted.pk)
    ).exists()


def test_parameterized_candidate_references_are_deferred_until_binding():
    work, cell, candidate = inputs()
    document = {
        "parameters": {
            "candidate": {"type": "string", "default": str(candidate.pk)},
            "fingerprint": {"type": "string", "default": candidate.fingerprint},
        },
        "nodes": [
            {
                "id": "candidate",
                "kind": "predict",
                "title": "Candidate",
                "position": {"x": 0, "y": 0},
                "config": {
                    "model": {
                        "asset": {"$parameter": "candidate"},
                        "fingerprint": {"$parameter": "fingerprint"},
                    }
                },
            }
        ],
        "edges": [],
        "outputs": {},
    }
    saved = research_experiments.validate_document(work.project, document)
    assert saved["nodes"][0]["config"]["model"]["asset"] == {"$parameter": "candidate"}


def test_compare_keeps_candidate_provenance_through_join():
    from overbae.services.experiment_interfaces import output_formats

    document = {
        "nodes": [
            {
                "id": "score",
                "kind": "evaluate",
                "config": {},
                "operation": {"tool": "score", "arguments": {"operation": "run"}},
            },
            {"id": "join", "kind": "join", "config": {}},
            {"id": "select", "kind": "compare", "config": {}},
        ],
        "edges": [
            {"source": "score", "output": "scores", "target": "join", "input": "scores"},
            {"source": "join", "output": "scores", "target": "select", "input": "scores"},
        ],
    }
    assert output_formats(document, "select", "model") == ["candidate.definition"]


def test_checkpoint_asset_resolves_to_verified_native_binding_and_rejects_catalogue_predict(
    settings, tmp_path
):
    from test_experiment_evidence import retained_training

    experiment, previous, campaign = retained_training(settings, tmp_path)
    binding = previous.execution.nodes.get(node="train").outputs["model"]
    candidate = assets.publish(
        experiment.project,
        campaign.created_by,
        kind="candidate",
        name="Retained checkpoint",
        specification={"kind": "checkpoint", "checkpoint": binding},
        request_key="checkpoint",
    )
    document = deepcopy(experiment.revisions.get(number=2).document)
    document["nodes"] = [node for node in document["nodes"] if node["kind"] == "data"] + [
        {
            "id": "retained",
            "kind": "evaluate",
            "title": "Retained checkpoint",
            "position": {"x": 0, "y": 0},
            "config": {"model": {"asset": str(candidate.pk), "fingerprint": candidate.fingerprint}},
            "operation": {"tool": "training", "arguments": {"operation": "inspect"}},
        }
    ]
    document["edges"] = []
    document["outputs"] = {"candidate": {"node": "retained", "port": "scores"}}
    research_experiments.revise(
        experiment, expected_version=2, document=document, request_key="retain-model"
    )
    run = experiment_engine.start(
        experiment,
        campaign.created_by,
        revision=3,
        request_key="reuse-model",
        budget={},
    )
    experiment_engine.advance(run.pk)
    run.refresh_from_db()
    assert run.state == "completed", list(run.execution.nodes.values("node", "state", "error"))
    assert run.execution.nodes.get(node="retained").inputs["model"] == binding
    from overbae.services import research_evidence

    assert not research_evidence.campaigns(run).filter(pk=campaign.pk).exists()
    assert research_evidence.campaigns(run, observe=True).filter(pk=campaign.pk).exists()
    document["nodes"].append(
        {
            "id": "predict",
            "kind": "predict",
            "title": "Predict",
            "position": {"x": 0, "y": 0},
            "config": {"model": {"asset": str(candidate.pk), "fingerprint": candidate.fingerprint}},
            "operation": {"tool": "prediction", "arguments": {"operation": "run"}},
        }
    )
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "predict", "input": "data"},
    ]
    document["outputs"] = {"predictions": {"node": "predict", "port": "predictions"}}
    research_experiments.revise(
        experiment, expected_version=3, document=document, request_key="wrong-adapter"
    )
    with pytest.raises(InputValidationError):
        experiment_engine.start(
            experiment,
            campaign.created_by,
            revision=4,
            request_key="wrong-adapter",
            budget={},
        )


def test_exhausted_owner_settles_prediction_attempts_instead_of_leaving_running_work():
    from overbae.services import research_agent

    work, cell, candidate = inputs()
    predicted = predictions.create(work, candidate.pk, cell.pk, "predict")
    work.state = "exhausted"
    work.result = {"reason": "model_call_limit"}
    work.save(update_fields=["state", "result"])
    research_agent.reconcile(work)
    predicted.refresh_from_db()
    assert predicted.state == "cancelled"
    assert not predicted.rows.filter(state__in=["queued", "running", "pending"]).exists()


def test_agent_can_plan_component_ports_before_authoring_without_executing_a_draft():
    from test_research_experiments import setup_experiment, start

    from overbae.services import research, research_agent

    experiment, user, _ = setup_experiment()
    assignment = start(experiment, user)
    lead = assignment.agents.get(parent__isnull=True)
    document = deepcopy(experiment.revisions.get().document)
    document["nodes"].extend(
        [
            {
                "id": "profile",
                "kind": "component",
                "title": "Profile data",
                "position": {"x": 500, "y": 0},
                "config": {
                    "ports": {"inputs": {"examples": "data"}, "outputs": {"report": "artifact"}}
                },
            },
            {
                "id": "validate",
                "kind": "validate",
                "title": "Validate report",
                "position": {"x": 900, "y": 0},
            },
        ]
    )
    document["edges"] = [
        {"source": "data_0", "output": "data", "target": "profile", "input": "examples"},
        {"source": "profile", "output": "report", "target": "validate", "input": "artifact"},
    ]
    document["outputs"] = {"report": {"node": "validate", "port": "artifact"}}
    plan = research.claim(
        lead,
        "component-plan",
        "experiment",
        {"operation": "plan", "revision": 1, "document": document},
    )
    research_agent.run_tools(lead)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.result
    assert "asset" in {tool["function"]["name"] for tool in research_agent.definitions(lead)}
    with pytest.raises(InputValidationError, match="published asset"):
        experiment_engine.start(experiment, user, revision=2, request_key="unconfigured", budget={})
    assert not assignment.artifacts.exists()
