import json

import pytest

from overbae.models import Dataset, FinetuningJob, Project
from overbae.services import (
    generation_evaluation,
    native_evaluation,
    text_evaluation,
    tool_evaluation,
)
from overbae.services.datasets import land

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


@pytest.mark.parametrize("kind", ["rouge", "tool_calls"])
@pytest.mark.parametrize("business_input", [False, True])
@pytest.mark.parametrize("purpose", ["development", "final"])
def test_sealed_chat_conversion_keeps_answers_out_of_requests(
    settings, tmp_path, kind, business_input, purpose
):
    settings.MEDIA_ROOT = tmp_path
    project = Project.objects.create(name="Sealed chat")
    dataset = Dataset.objects.create(
        project=project, name="Chat", intent="train" if purpose == "development" else "eval"
    )
    response = {"role": "assistant", "content": "The reference answer"}
    record = {"messages": [{"role": "user", "content": "Find the answer"}, response]}
    if business_input:
        record["input"] = {"task": "Find the answer", "max_steps": 12}
    if kind == "tool_calls":
        response["content"] = None
        response["tool_calls"] = [
            {
                "id": "call_lookup",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"id":7}'},
            }
        ]
        record["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "parameters": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}},
                        "required": ["id"],
                    },
                },
            }
        ]
    land.land_rows(dataset, [record])
    dataset.refresh_from_db()
    cell = dataset.active_cell
    original = cell.fingerprint
    generation_evaluation.check_cell(cell, purpose=purpose)
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        base_model="Qwen/Qwen3.5-0.8B",
        hyperparameters={"objective": "sft"},
        status="succeeded",
    )
    plan = native_evaluation.create_plan(
        project,
        name="Sealed chat",
        request_key=kind,
        final_cell=cell,
        participants=[
            {"key": "base", "name": "Base", "kind": "foundation", "job": str(job.pk)},
            {"key": "candidate", "name": "Candidate", "kind": "trained", "job": str(job.pk)},
        ],
        baseline="base",
        generation={"kind": kind, "max_new_tokens": 128},
        purpose=purpose,
    )
    source = native_evaluation.seal_suite(plan, "final")
    request = json.loads(source.read_text())
    assert request["input"]["messages"] == [record["messages"][0]]
    assert request["input"].get("tools") == record.get("tools")
    assert "task" not in request["input"]
    assert "expected_output" not in request
    reference = json.loads((source.parent / "references.jsonl").read_text())
    assert reference["reference"]
    cell.refresh_from_db()
    assert cell.fingerprint == original
    dataset.intent = "train"
    dataset.save(update_fields=["intent"])
    with pytest.raises(ValueError, match="sealed evaluation"):
        generation_evaluation.check_cell(cell)


@pytest.mark.parametrize("fault", ["conflicting_input", "answer_in_history", "missing_reference"])
def test_sealed_chat_rejects_ambiguous_prediction_boundaries(settings, tmp_path, fault):
    settings.MEDIA_ROOT = tmp_path
    project = Project.objects.create(name="Bad sealed chat")
    dataset = Dataset.objects.create(project=project, name="Final", intent="eval")
    messages = [{"role": "user", "content": "Question"}, {"role": "assistant", "content": "Answer"}]
    record = {"messages": messages}
    if fault == "conflicting_input":
        record["input"] = {"messages": [{"role": "user", "content": "Different question"}]}
    elif fault == "answer_in_history":
        messages[:0] = [{"role": "assistant", "content": "Leaked answer"}]
    else:
        messages.pop()
    land.land_rows(dataset, [record])
    dataset.refresh_from_db()
    with pytest.raises(ValueError):
        text_evaluation.write_suite(dataset.active_cell, tmp_path / fault)
    assert not (tmp_path / fault).exists()


def test_tool_qualification_seals_references_and_scores_malformed_outputs(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    project = Project.objects.create(name="Tool qualification")
    dataset = Dataset.objects.create(project=project, name="Final", intent="eval")
    tool = {
        "type": "function",
        "function": {
            "name": "lookup",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "required": ["id"],
            },
        },
    }
    land.land_rows(
        dataset,
        [
            {
                "input": {
                    "messages": [{"role": "user", "content": f"Find record {i}"}],
                    "tools": [tool],
                },
                "expected_output": {
                    "role": "assistant",
                    "tool_calls": [{"function": {"name": "lookup", "arguments": {"id": i}}}],
                },
                "group": str(i),
            }
            for i in range(3)
        ],
    )
    dataset.refresh_from_db()
    job = FinetuningJob.objects.create(
        project=project,
        dataset=dataset,
        base_model="Qwen/Qwen3.5-0.8B",
        hyperparameters={"objective": "sft"},
        status="succeeded",
    )
    plan = native_evaluation.create_plan(
        project,
        name="Qualification",
        request_key="tools",
        final_cell=dataset.active_cell,
        participants=[
            {"key": "base", "name": "Base", "kind": "foundation", "job": str(job.pk)},
            {"key": "candidate", "name": "Candidate", "kind": "trained", "job": str(job.pk)},
        ],
        baseline="base",
        generation={"kind": "tool_calls", "max_new_tokens": 128},
    )
    source = native_evaluation.seal_suite(plan, "final")
    requests = [json.loads(line) for line in source.read_text().splitlines()]
    assert all(set(row) == {"key", "input", "input_sha256"} for row in requests)
    assert all(len(row["input"]["messages"]) == 1 for row in requests)
    for arm in ("base", "candidate"):
        (source.parent / f"{arm}.jsonl").write_text(
            "".join(
                json.dumps(
                    {
                        "key": row["key"],
                        "input_sha256": row["input_sha256"],
                        "finish_reason": "stop",
                        "output": json.dumps(
                            {"name": "lookup", "arguments": {"id": int(row["key"])}}
                        )
                        if arm == "candidate"
                        else "[null]",
                    }
                )
                + "\n"
                for row in requests
            )
        )
    result = tool_evaluation.compare(source.parent, baseline="base", candidate="candidate", seed=1)
    assert result["baseline"]["benchmarks"]["Final"]["scored"] == 3
    assert result["baseline"]["benchmarks"]["Final"]["accuracy"] == 0
    assert result["candidate"]["benchmarks"]["Final"]["accuracy"] == 1
    assert result["paired"]["delta"] == 1
    assert result["candidate"]["benchmarks"]["Final"]["metrics"]["schema_valid"]["mean"] == 1
    assert result["candidate"]["benchmarks"]["Final"]["slices"]["tool_call"] == {
        "correct": 3,
        "scored": 3,
        "accuracy": 1,
    }
    path = source.parent / "candidate.jsonl"
    path.write_text(path.read_text() * 2)
    with pytest.raises(ValueError, match="unique"):
        tool_evaluation.compare(source.parent, baseline="base", candidate="candidate", seed=1)


@pytest.mark.parametrize("kind", ["rouge", "tool_calls"])
def test_native_foundation_generation_needs_no_training_job(settings, tmp_path, fake_modal, kind):
    settings.MEDIA_ROOT = tmp_path
    project = Project.objects.create(name="Foundation generation")
    dataset = Dataset.objects.create(project=project, name="Development", intent="eval")
    response = {"role": "assistant", "content": "4"}
    row = {"messages": [{"role": "user", "content": "What is 2 plus 2?"}, response]}
    if kind == "tool_calls":
        row["tools"] = [
            {
                "type": "function",
                "function": {"name": "add", "parameters": {"type": "object", "properties": {}}},
            }
        ]
        response.update(
            content=None,
            tool_calls=[
                {
                    "id": "call_add",
                    "type": "function",
                    "function": {"name": "add", "arguments": "{}"},
                }
            ],
        )
    land.land_rows(dataset, [row])
    dataset.refresh_from_db()
    model = "Qwen/Qwen3.5-0.8B"
    plan = native_evaluation.create_plan(
        project,
        name="Foundation",
        request_key=kind,
        final_cell=dataset.active_cell,
        participants=[{"key": "base", "name": "Base", "kind": "foundation", "model": model}],
        baseline="base",
        generation={"kind": kind, "max_new_tokens": 128},
        purpose="development",
    )
    received = []
    fake_modal.deploy(
        plan.config["runtime"]["app"],
        "prepare_chat",
        lambda *args, **kwargs: received.append((args, kwargs)),
    )
    native_evaluation.submit(plan, "final_prepare")
    args, kwargs = received[0]
    assert args[1] is None
    assert kwargs["foundation"]["model"] == model
    assert kwargs["foundation"]["hf_model"]
    assert kwargs["inference"]["generation"]["kind"] == kind
    source = native_evaluation.seal_suite(plan, "final")
    assert json.loads(source.read_text())["input"]["messages"] == row["messages"][:-1]
    assert not FinetuningJob.objects.filter(project=project).exists()
