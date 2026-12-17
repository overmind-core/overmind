from __future__ import annotations

import time
import uuid
from unittest.mock import patch

import pytest
from conftest import frozen_dataset
from django.urls import reverse
from factories import auth_client, make_matrix_row, make_span, make_user
from job_queue import queued

from collector import store_spans
from overbae.models import (
    Capability,
    Dataset,
    EvalSet,
    FinetuningJob,
    Project,
    ProjectMembership,
    User,
)
from overbae.services.datasets import rows as row_store
from overbae.services.finetuning_pricing import (
    estimate_training_cost,
    estimate_training_time_s,
    humanize_duration,
)
from overbae.services.recommendation.analysis import build_analysis
from overbae.services.recommendation.capability_context import collect_capability_context
from overbae.tasks.finetuning import follow_training

pytestmark = [pytest.mark.django_db, pytest.mark.covers("plans")]


def _setup() -> tuple[User, Project, Capability]:
    u = make_user()
    p = Project.objects.create(name="P", slug=f"p-{uuid.uuid4().hex[:8]}", owner=u)
    ProjectMembership.objects.create(user=u, project=p)
    slug = f"a-{uuid.uuid4().hex[:8]}"
    a = Capability.objects.create(project=p, name=slug, slug=slug)
    return u, p, a


def _dataset(
    project: Project, capability: Capability, *, intent: str, trace_ids: list[str]
) -> Dataset:
    rows = []
    for i, tid in enumerate(trace_ids):
        row = {
            "messages": [
                {"role": "user", "content": f"q{tid or i}"},
                {"role": "assistant", "content": f"a{i}"},
            ]
        }
        if intent == "eval":
            row = {"input": f"q{tid or i}", "expected_output": f"a{i}"}
        if tid:
            row["trace_id"] = tid
        rows.append(row)
    return frozen_dataset(
        project,
        rows,
        capability=capability,
        name=f"{intent}-{uuid.uuid4().hex[:6]}",
        contract=intent,
    )


def test_modal_estimate_uses_its_per_second_gpu_rate():
    tokens = 1_000_000
    seconds = estimate_training_time_s(tokens, total_params_b=4, use_lora=True)
    estimate = estimate_training_cost(tokens, total_params_b=4, use_lora=True, backend="modal")
    assert estimate["usd"] == pytest.approx(round(seconds * 0.001097, 4))


def test_cost_estimate_none_for_unpriced_backend_or_empty():
    assert estimate_training_cost(0, total_params_b=8, use_lora=True, backend="modal") is None
    assert estimate_training_cost(1000, total_params_b=8, use_lora=True, backend="unknown") is None


def test_time_estimate_scales_with_model_size_and_tokens():
    small = estimate_training_time_s(1_000_000, total_params_b=1, use_lora=True)
    large = estimate_training_time_s(1_000_000, total_params_b=70, use_lora=True)
    more_tokens = estimate_training_time_s(10_000_000, total_params_b=70, use_lora=True)
    full_ft = estimate_training_time_s(1_000_000, total_params_b=70, use_lora=False)
    assert small < large < more_tokens
    assert full_ft > large  # 6·N·D vs 4·N·D
    # Overhead floor: even a zero-token run isn't instant.
    assert estimate_training_time_s(0, total_params_b=1, use_lora=True) >= 600


def test_humanize_duration():
    assert humanize_duration(30) == "<1 min"
    assert humanize_duration(720) == "12 min"
    assert humanize_duration(3900) == "1 h 05 min"
    assert humanize_duration(2 * 86400 + 3 * 3600) == "2 d 3 h"


def test_estimate_training_run_uses_epochs_and_lora():
    from overbae.services.finetuning_pricing import estimate_training_run

    one = estimate_training_run(
        dataset_tokens=10_000,
        n_epochs=1,
        total_params_b=8,
        use_lora=True,
        backend="modal",
    )
    three = estimate_training_run(
        dataset_tokens=10_000,
        n_epochs=3,
        total_params_b=8,
        use_lora=True,
        backend="modal",
    )
    full = estimate_training_run(
        dataset_tokens=10_000,
        n_epochs=1,
        total_params_b=8,
        use_lora=False,
        backend="modal",
    )
    assert three["trained_tokens"] == one["trained_tokens"] * 3
    assert three["time_estimate"]["seconds"] > one["time_estimate"]["seconds"]
    assert full["time_estimate"]["seconds"] >= one["time_estimate"]["seconds"]
    assert one["cost_estimate"] is not None
    assert three["cost_estimate"]["usd"] >= one["cost_estimate"]["usd"]


_STATS = {
    "num_examples": 500,
    "avg_input_chars": 300,
    "avg_output_chars": 60,
    "has_tool_calling": False,
    "max_token_length": 200,
}


def _analysis(**kwargs):
    return build_analysis(
        _STATS, task_type="classification", task_type_source="heuristic", **kwargs
    )


def test_analysis_builds_costed_candidates():
    analysis = _analysis()

    candidates = analysis["candidates"]
    assert candidates
    assert sum(r["selected"] for r in candidates) == 1
    assert analysis["shown"][0] == next(r["model"] for r in candidates if r["selected"])

    # dataset tokens: 500 × 360 chars / 3 chars-per-token = 60 000
    assert analysis["dataset"]["total_tokens"] == 60_000

    for r in candidates:
        assert r["gpu_config"]["gpu_type"]
        assert r["gpu_config"]["num_gpus"] == 1
        assert r["time_estimate"]["seconds"] > 0
        assert r["time_estimate"]["human"]
        assert "total_params_b" in r
        assert isinstance(r["training_type"]["lora"]["enabled"], bool)
        assert isinstance(r["training_type"]["full"]["enabled"], bool)
        epochs = r["hyperparams"]["n_epochs"]
        if r["cost_estimate"] is not None:
            assert r["cost_estimate"]["trained_tokens"] == 60_000 * epochs


def test_recommended_hyperparams_scale_with_dataset_size():
    from django.test import override_settings

    from overbae.services.recommendation.hyperparams import (
        compute_hyperparams,
        hyperparam_provenance,
    )

    entry = {"min_batch_size": 1, "max_batch_size": 32, "total_params_b": 8.0}
    with override_settings(FINETUNING_BACKEND="modal"):
        thousands = compute_hyperparams(5_000, model_entry=entry)
        large = compute_hyperparams(19_704, model_entry=entry)

        assert thousands["batch_size"] == 10  # 0.2% of 5 000
        assert large["batch_size"] == 32  # 0.2% of 19 704, capped at catalog max
        assert large["n_epochs"] == 2  # ≥10k rows: fewer passes

        steps = (19_704 // large["batch_size"]) * large["n_epochs"]
        assert steps < 2_000

        reasons = hyperparam_provenance(
            large, num_examples=19_704, params_b=8.0, use_lora=True, backend="modal"
        )
        assert "optimizer steps" in reasons["batch_size"]
        assert "at batch 1" in reasons["batch_size"]
        assert "large dataset" in reasons["n_epochs"]


def test_analysis_embeds_capability_context(trace_collector):
    _, _, capability = _setup()[0:3]
    ctx = collect_capability_context(capability)
    analysis = _analysis(capability_context=ctx)
    assert analysis["capability_context"]["capability_id"] == str(capability.id)
    assert analysis["capability_context"]["traces"]["n"] == 0


def test_capability_context_reads_what_its_traces_show(trace_collector):
    _, project, capability = _setup()
    now = time.time_ns()
    old = now - 40 * 24 * 3600 * 10**9
    spans = []
    for start, failed in ((old, False), (now, False), (now, True)):
        root = make_span(
            project,
            capability=capability,
            span_type="workflow",
            status_code=2 if failed else 1,
            start_ns=start,
            end_time_ns=start + 2_000_000,
        )
        tool = make_span(
            project,
            trace_id=root.trace_id,
            parent_span_id=root.span_id,
            capability=capability,
            name="lookup",
            span_type="tool_call",
            status_code=root.status_code,
            start_ns=start,
            end_time_ns=start,
        )
        call = make_span(
            project,
            trace_id=root.trace_id,
            parent_span_id=root.span_id,
            capability=capability,
            span_type="llm_call",
            start_ns=start,
            end_time_ns=start,
            attributes={
                "gen_ai.request.model": "gpt-4o",
                "gen_ai.usage.input_tokens": 100,
                "gen_ai.usage.output_tokens": 20,
            },
        )
        spans += [root, tool, call]
    store_spans(project, *spans)

    context = collect_capability_context(capability)

    assert context["usage"] == {
        "llm_calls": 3,
        "tool_calls": 3,
        "prompt_tokens": 300,
        "completion_tokens": 60,
        "models_used": {"gpt-4o": 3},
    }
    # Runs and tools cover the last thirty days.
    assert context["traces"] == {
        "window_days": 30,
        "n": 2,
        "errors": 1,
        "error_rate": 0.5,
        "avg_duration_ms": 2.0,
        "p95_duration_ms": 2.0,
    }
    assert context["graph_tools"] == [{"name": "lookup", "calls": 2, "error_calls": 1}]


def test_capability_context_without_a_collector_leaves_the_traces_unknown(settings):
    _, _, capability = _setup()
    settings.OTEL_URL = ""
    context = collect_capability_context(capability)
    assert (context["usage"], context["traces"], context["graph_tools"]) == (None, None, None)
    assert context["name"] == capability.name


def test_overlapping_trace_ids_intersects_on_source_trace():
    _, p, a = _setup()
    train = _dataset(p, a, intent="ft", trace_ids=["t1", "t2", "t3", ""])
    eval_ds = _dataset(p, a, intent="eval", trace_ids=["t2", "t3", "t4"])
    overlap = row_store.trace_ids(train.active_cell) & row_store.trace_ids(eval_ds.active_cell)
    assert overlap == {"t2", "t3"}
    # Blank trace ids never match.
    blank_train = _dataset(p, a, intent="ft", trace_ids=["", ""])
    assert (
        row_store.trace_ids(blank_train.active_cell) & row_store.trace_ids(eval_ds.active_cell)
        == set()
    )


def test_dataset_overlap_endpoint():
    u, p, a = _setup()
    train = _dataset(p, a, intent="ft", trace_ids=["t1", "t2", "t3"])
    eval_ds = _dataset(p, a, intent="eval", trace_ids=["t3", "t4"])

    r = auth_client(u).get(
        reverse("finetuningjob-dataset-overlap"),
        {"dataset": str(train.id), "eval_dataset": str(eval_ds.id)},
    )
    assert r.status_code == 200, r.data
    assert r.data["overlap_count"] == 1
    assert r.data["train_total"] == 3
    assert "content" in r.data["basis"]
    assert r.data["near_duplicate_check"] == "not_checked"
    assert "trace_id" in r.data["examples"][0]["matches"]


def test_dataset_overlap_endpoint_scopes_to_user_projects():
    u, p, a = _setup()
    train = _dataset(p, a, intent="ft", trace_ids=["t1"])
    _u2, p2, a2 = _setup()
    foreign_eval = _dataset(p2, a2, intent="eval", trace_ids=["t1"])

    r = auth_client(u).get(
        reverse("finetuningjob-dataset-overlap"),
        {"dataset": str(train.id), "eval_dataset": str(foreign_eval.id)},
    )
    assert r.status_code == 404


def test_job_create_persists_eval_dataset_and_eval_set():
    u, p, a = _setup()
    train = _dataset(p, a, intent="ft", trace_ids=["t1", "t2"])
    eval_ds = _dataset(p, a, intent="eval", trace_ids=["t3"])
    eval_set = EvalSet.objects.create(project=p, capability=a, name="active set")
    eval_set.rows.add(make_matrix_row(eval_set.project))

    r = auth_client(u).post(
        reverse("finetuningjob-list"),
        {
            "project": str(p.id),
            "capability": str(a.id),
            "dataset": str(train.id),
            "eval_dataset": str(eval_ds.id),
            "eval_set": str(eval_set.id),
            "name": "with-eval",
            "base_model": "meta-llama/Llama-3.2-3B-Instruct",
            "hyperparameters": {"n_epochs": 1},
        },
        format="json",
    )
    assert r.status_code == 201, r.data
    job = FinetuningJob.objects.get(pk=r.data["id"])
    assert job.eval_dataset_id == eval_ds.id
    assert job.eval_set_id == eval_set.id


def test_job_create_rejects_eval_set_with_no_generative_members():
    u, p, a = _setup()
    train = _dataset(p, a, intent="ft", trace_ids=["t1"])
    eval_ds = _dataset(p, a, intent="eval", trace_ids=["t2"])
    eval_set = EvalSet.objects.create(project=p, capability=a, name="empty set")

    r = auth_client(u).post(
        reverse("finetuningjob-list"),
        {
            "project": str(p.id),
            "capability": str(a.id),
            "dataset": str(train.id),
            "eval_dataset": str(eval_ds.id),
            "eval_set": str(eval_set.id),
            "name": "empty-eval-set",
            "base_model": "meta-llama/Llama-3.2-3B-Instruct",
            "hyperparameters": {"n_epochs": 1},
        },
        format="json",
    )
    assert r.status_code == 400
    assert "eval_set" in r.data
    assert not queued(follow_training)


def test_job_create_rejects_non_eval_intent_eval_dataset():
    u, p, a = _setup()
    train = _dataset(p, a, intent="ft", trace_ids=["t1"])
    wrong = _dataset(p, a, intent="ft", trace_ids=["t2"])
    eval_set = EvalSet.objects.create(project=p, capability=a, name="Eval set")

    r = auth_client(u).post(
        reverse("finetuningjob-list"),
        {
            "project": str(p.id),
            "dataset": str(train.id),
            "eval_dataset": str(wrong.id),
            "eval_set": str(eval_set.id),
            "name": "bad-eval",
            "base_model": "meta-llama/Llama-3.2-3B-Instruct",
        },
        format="json",
    )
    assert r.status_code == 400
    assert "eval_dataset" in r.data
    assert not queued(follow_training)


def test_job_create_allows_evaluation_that_may_exceed_serving_context():
    u, project, capability = _setup()
    train = _dataset(project, capability, intent="ft", trace_ids=["train"])
    eval_set = EvalSet.objects.create(project=project, capability=capability, name="Evaluation")
    eval_set.rows.add(make_matrix_row(eval_set.project))
    evaluation = frozen_dataset(
        project,
        [{"input": "x" * 120000, "expected_output": "answer"}],
        capability=capability,
        contract="eval",
    )
    response = auth_client(u).post(
        reverse("finetuningjob-list"),
        {
            "project": str(project.pk),
            "capability": str(capability.pk),
            "dataset": str(train.pk),
            "eval_dataset": str(evaluation.pk),
            "name": "Oversized evaluation",
            "eval_set": str(eval_set.pk),
            "base_model": "Qwen/Qwen3.6-27B",
        },
        format="json",
    )
    assert response.status_code == 201, response.data
    assert FinetuningJob.objects.filter(project=project).exists()
    assert len(queued(follow_training)) == 1


@pytest.mark.usefixtures("trace_collector")
def test_recommendation_warns_without_excluding_models_for_evaluation_context():
    u, project, capability = _setup()
    train = _dataset(project, capability, intent="ft", trace_ids=["train"])
    evaluation = frozen_dataset(
        project,
        [{"input": "x" * 1_200_000, "expected_output": "answer"}],
        capability=capability,
        contract="eval",
    )
    response = auth_client(u).post(
        reverse("finetuningjob-recommend"),
        {"dataset_id": str(train.pk), "eval_dataset_id": str(evaluation.pk)},
        format="json",
    )
    assert response.status_code == 200, response.data
    exclusions = {row["model"]: row["reason"] for row in response.data["excluded"]}
    assert "Qwen/Qwen3.6-27B" not in exclusions
    qwen = next(c for c in response.data["candidates"] if c["model"] == "Qwen/Qwen3.6-27B")
    assert "reserved output" in qwen["serving_context"]["warnings"][0]
    for candidate in response.data["candidates"]:
        plan = candidate["serving_context"]
        assert plan["rows"] == 1
        assert plan["max_model_len"] >= plan["required_context"] or plan["warnings"]
        assert plan["max_model_len"] <= plan["model_context_limit"]


def test_recommend_endpoint_answers_the_same_way_twice():
    u, p, a = _setup()
    ds = _dataset(p, a, intent="ft", trace_ids=["t1"])

    client = auth_client(u)
    payload = {"dataset_id": str(ds.id), "capability_id": str(a.id)}
    first = client.post(reverse("finetuningjob-recommend"), payload, format="json")
    second = client.post(reverse("finetuningjob-recommend"), payload, format="json")

    assert first.status_code == 200, first.data
    assert second.status_code == 200, second.data
    assert first.data["task_type"]
    assert [c["model"] for c in first.data["candidates"]] == [
        c["model"] for c in second.data["candidates"]
    ]
    assert first.data["capability_context"]["capability_id"] == str(a.id)


@pytest.mark.usefixtures("trace_collector")
def test_recommend_endpoint_uses_selected_capability_then_dataset_for_none():
    u, p, capability = _setup()
    capability.description = "Generate Python code from requirements."
    capability.save(update_fields=["description"])
    dataset = _dataset(p, capability, intent="train", trace_ids=["code-1"])
    client = auth_client(u)
    with patch(
        "overbae.services.codebase.task_type.call_llm",
        return_value=('{"task_type":"code_generation"}', {}),
    ) as classify:
        selected = client.post(
            reverse("finetuningjob-recommend"),
            {"dataset_id": str(dataset.id), "capability_id": str(capability.id)},
            format="json",
        )
        unassigned = client.post(
            reverse("finetuningjob-recommend"),
            {"dataset_id": str(dataset.id), "capability_id": None},
            format="json",
        )

    classify.assert_called_once()
    assert selected.status_code == unassigned.status_code == 200
    assert selected.data["task_type"] == "code_generation"
    assert selected.data["task_type_source"] == "capability"
    assert selected.data["skill_weights"]["Coding"] == 0.6
    assert unassigned.data["task_type_source"] == "heuristic"
    assert unassigned.data["capability_context"] is None


def test_estimate_endpoint_scales_with_epochs_and_lora():
    from overbae.services.recommendation import find_catalog_model, tier_models

    u, p, a = _setup()
    ds = _dataset(p, a, intent="ft", trace_ids=["t1", "t2", "t3"])
    # Seed real stats so token estimate is non-zero without needing datapoint rows.
    version = ds.active_cell
    version.stats = {
        "num_examples": 50_000,
        "avg_input_chars": 900,
        "avg_output_chars": 300,
        "has_tool_calling": False,
        "max_token_length": 400,
    }
    version.save(update_fields=["stats"])

    catalog = tier_models()
    model = next(
        m
        for ms in catalog.values()
        for m in ms
        if (kinds := m.get("training_type") or {}).get("lora", {}).get("enabled")
        and kinds.get("full", {}).get("enabled")
    )
    assert find_catalog_model(model["id"]) is not None

    client = auth_client(u)
    lora_1 = client.post(
        reverse("finetuningjob-estimate"),
        {
            "dataset_id": str(ds.id),
            "base_model": model["id"],
            "n_epochs": 1,
            "use_lora": True,
        },
        format="json",
    )
    lora_3 = client.post(
        reverse("finetuningjob-estimate"),
        {
            "dataset_id": str(ds.id),
            "base_model": model["id"],
            "n_epochs": 3,
            "use_lora": True,
        },
        format="json",
    )
    full_1 = client.post(
        reverse("finetuningjob-estimate"),
        {
            "dataset_id": str(ds.id),
            "base_model": model["id"],
            "n_epochs": 1,
            "use_lora": False,
        },
        format="json",
    )
    assert lora_1.status_code == 200, lora_1.data
    assert lora_3.status_code == 200, lora_3.data
    assert full_1.status_code == 200, full_1.data
    assert lora_3.data["trained_tokens"] == lora_1.data["trained_tokens"] * 3
    assert lora_3.data["time_estimate"]["seconds"] > lora_1.data["time_estimate"]["seconds"]
    assert full_1.data["time_estimate"]["seconds"] >= lora_1.data["time_estimate"]["seconds"]
    # Cost may be None for unpriced backends/sizes — only assert when both priced.
    if lora_1.data["cost_estimate"] and lora_3.data["cost_estimate"]:
        assert lora_3.data["cost_estimate"]["usd"] >= lora_1.data["cost_estimate"]["usd"]


def test_model_defaults_endpoint_derives_dataset_aware_hyperparams():
    from overbae.services.recommendation import tier_models

    u, p, a = _setup()
    ds = _dataset(p, a, intent="ft", trace_ids=["t1"])
    version = ds.active_cell
    version.stats = {
        "num_examples": 19_704,
        "avg_input_chars": 900,
        "avg_output_chars": 300,
        "has_tool_calling": False,
        "max_token_length": 400,
    }
    version.save(update_fields=["stats"])

    model = next(m for ms in tier_models().values() for m in ms)
    client = auth_client(u)
    r = client.post(
        reverse("finetuningjob-model-defaults"),
        {"dataset_id": str(ds.id), "base_model": model["id"]},
        format="json",
    )
    assert r.status_code == 200, r.data
    hp = r.data["hyperparams"]
    assert hp["batch_size"] > 1
    assert hp["batch_size"] <= (model.get("max_batch_size") or 64)
    assert hp["n_epochs"] <= 2  # ≥10k rows → few passes
    assert r.data["selected"] is False
    assert r.data["hyperparam_reasons"]["batch_size"]
    assert r.data["learning_rate_lora"] > 0

    unknown = client.post(
        reverse("finetuningjob-model-defaults"),
        {"dataset_id": str(ds.id), "base_model": "not/a-model"},
        format="json",
    )
    assert unknown.status_code == 400
