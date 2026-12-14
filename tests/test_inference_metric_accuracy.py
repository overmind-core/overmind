"""vLLM 0.25 (`--enable-per-request-metrics` + `include_metrics`) returns a `metrics`
block. The gateway prefers it over wall-clock, except on cold calls where boot time
must still land in cold_start_ms.
"""

from __future__ import annotations

import uuid

import pytest
from conftest import frozen_dataset
from factories import make_capability

from overbae.models import LiveScoringWork, Project, Span
from overbae.models.finetuning import FinetuningJob
from overbae.models.inference import DeployedModel, InferenceCall
from overbae.services.datasets.llm_calls import call_record
from overbae.services.deployed_chat import record_inference_call

pytestmark = [pytest.mark.django_db, pytest.mark.covers("measured-facts")]


def _model() -> DeployedModel:
    project = Project.objects.create(name="P", slug=f"p-{uuid.uuid4().hex[:8]}")
    return DeployedModel.objects.create(
        project=project,
        model_id=f"ft-{uuid.uuid4().hex[:8]}",
        status=DeployedModel.Status.READY,
        base_model_id="meta-llama/Llama-3.2-3B-Instruct",
    )


def test_warm_call_uses_vllm_metrics_not_wall_clock() -> None:
    m = _model()
    record_inference_call(
        m,
        usage={"prompt_tokens": 10, "completion_tokens": 100},
        latency_ms=5000.0,  # inflated wall-clock (network + queue) — must be ignored
        is_cold=False,
        metrics={
            "tokens_per_second": 103.2,
            "time_to_first_token_ms": 85.2,
            "generation_time_ms": 1240.5,
        },
    )
    call = InferenceCall.objects.get(deployed_model=m)
    assert call.tokens_per_second == pytest.approx(103.2)
    assert call.latency_ms == pytest.approx(85.2 + 1240.5)
    assert call.ttft_ms == pytest.approx(85.2)
    assert not Span.objects.filter(project=m.project).exists()


def test_cold_call_keeps_wall_clock_for_boot_overhead() -> None:
    m = _model()
    record_inference_call(
        m,
        usage={"completion_tokens": 100},
        latency_ms=42000.0,  # includes container boot
        is_cold=True,
        metrics={
            "tokens_per_second": 100.0,
            "time_to_first_token_ms": 80,
            "generation_time_ms": 900,
        },
    )
    call = InferenceCall.objects.get(deployed_model=m)
    assert call.tokens_per_second == pytest.approx(100.0)
    assert call.latency_ms == pytest.approx(42000.0)
    assert call.ttft_ms == pytest.approx(80)


def test_falls_back_to_wall_clock_without_metrics() -> None:
    m = _model()
    record_inference_call(
        m,
        usage={"completion_tokens": 200},
        latency_ms=1000.0,
        is_cold=False,
        metrics=None,
    )
    call = InferenceCall.objects.get(deployed_model=m)
    assert call.latency_ms == pytest.approx(1000.0)
    assert call.tokens_per_second == pytest.approx(200.0 / 1.0)
    assert call.ttft_ms is None


def test_record_clears_warming_stamp() -> None:
    from django.utils import timezone

    m = _model()
    DeployedModel.objects.filter(pk=m.pk).update(warming_started_at=timezone.now())
    record_inference_call(m, usage={"completion_tokens": 1}, latency_ms=10.0)
    m.refresh_from_db()
    assert m.warming_started_at is None


@pytest.mark.covers("llm-gateway")
def test_served_call_becomes_a_scored_capability_span() -> None:
    m = _model()
    capability = make_capability(m.project)
    job = FinetuningJob.objects.create(
        project=m.project,
        capability=capability,
        dataset=_dataset(capability),
        base_model="meta-llama/Llama-3.2-3B-Instruct",
        status=FinetuningJob.Status.SUCCEEDED,
    )
    m.finetuning_job = job
    m.save(update_fields=["finetuning_job"])
    record_inference_call(
        m,
        usage={"prompt_tokens": 4, "completion_tokens": 2},
        latency_ms=900,
        metrics={"time_to_first_token_ms": 40, "generation_time_ms": 100, "tokens_per_second": 20},
        requested_model=f"overmind/{capability.id}",
        messages=[{"role": "user", "content": "Hi"}],
        output_message={"role": "assistant", "content": "Hello"},
        traceparent="00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
        streaming=True,
        finish_reason="stop",
    )
    span = Span.objects.get(project=m.project)
    assert span.trace_id == "0123456789abcdef0123456789abcdef"
    assert span.parent_span_id == "0123456789abcdef"
    assert span.capability_id == capability.id
    assert span.service_name == "overmind.inference"
    assert span.attributes["genai.time_to_first_token_seconds"] == pytest.approx(0.04)
    assert "genai.cost" not in span.attributes
    assert call_record(span)["messages"][-1]["content"] == "Hello"
    assert LiveScoringWork.objects.filter(project=m.project, key=span.span_id).exists()


def _dataset(capability):
    return frozen_dataset(
        capability.project, [{"input": {"q": "test"}}], capability=capability, contract="eval"
    )
