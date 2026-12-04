import copy
import json

import pytest

from modal_shared.tool_evaluation import freeze_case, score_prediction
from modal_shared.training_monitoring import resolve_policy
from modal_shared.training_monitoring_runtime import Monitor

pytestmark = pytest.mark.covers("metrics-math")


def conversation():
    return {
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "parameters": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}},
                        "required": ["id"],
                        "additionalProperties": False,
                    },
                },
            }
        ],
        "messages": [
            {"role": "user", "content": "Find record 7"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"function": {"name": "lookup", "arguments": '{"id":7}'}}],
            },
            {"role": "tool", "content": "Secret reference result"},
            {"role": "assistant", "content": "Reference final answer"},
        ],
    }


def test_tool_probe_uses_first_input_prefix_without_reference_call_or_result():
    case = freeze_case(conversation())
    assert case["messages"] == [{"role": "user", "content": "Find record 7"}]
    assert case["expected"] == [{"name": "lookup", "arguments": {"id": 7}}]
    changed = copy.deepcopy(case)
    changed["expected"][0]["arguments"]["id"] = 8
    with pytest.raises(ValueError, match="changed"):
        score_prediction('{"name":"lookup","arguments":{"id":8}}', changed)


@pytest.mark.parametrize(
    "prediction,passed",
    [
        ('<tool_call>{"name":"lookup","arguments":{"id":7}}</tool_call>', True),
        (
            "<tool_call>\n<function=lookup>\n<parameter=id>7</parameter>\n</function>\n</tool_call>",
            True,
        ),
        ('{"name":"lookup","arguments":{"id":"7"}}', False),
        ('{"name":"lookup","arguments":{"id":true}}', False),
        ('{"name":"lookup","arguments":{"id":7,"hidden":1}}', False),
        ('{"name":"other","arguments":{"id":7}}', False),
        ('{"name":"lookup","arguments":{"id":7,"id":8}}', False),
        ('<tool_call>{"name":"lookup","arguments":{"id":7}}', False),
        ("I cannot find that record.", False),
        ("[1]", False),
        ("[null]", False),
        ('{"tool_calls":[{"function":null}]}', False),
    ],
)
def test_tool_prediction_checks_declared_function_and_exact_typed_arguments(prediction, passed):
    result = score_prediction(prediction, freeze_case(conversation()))
    assert result["passed"] is passed
    assert result["scoring_status"] == "completed"
    json.dumps(result, allow_nan=False)


def test_qwen_xml_preserves_scalar_types_and_allows_introductory_text():
    row = conversation()
    values = {"flag": True, "missing": None, "identifier": "7"}
    row["tools"][0]["function"]["parameters"] = {
        "type": "object",
        "properties": {
            "flag": {"type": "boolean"},
            "missing": {"type": ["null", "integer"]},
            "identifier": {"type": "string"},
        },
    }
    row["messages"][1]["tool_calls"][0]["function"]["arguments"] = values
    text = (
        "I will look it up.\n<tool_call><function=lookup>"
        "<parameter=flag>True</parameter><parameter=missing>None</parameter>"
        "<parameter=identifier>7</parameter></function></tool_call>"
    )
    assert score_prediction(text, freeze_case(row))["passed"]


def test_blank_output_is_not_successful_abstention():
    row = conversation()
    row["messages"][1] = {"role": "assistant", "content": "Please supply a record number"}
    assert not score_prediction("", freeze_case(row))["passed"]


def test_generation_selection_preserves_better_tool_quality_despite_lower_loss(tmp_path):
    policy = resolve_policy(
        {
            "mode": "steps",
            "interval_steps": 1,
            "selection": "generation",
            "generation_every": 1,
            "generation": {"kind": "tool_calls", "sample": 2},
        },
        has_development=True,
        provider="modal",
    )
    rows = [{"key": str(i), "input_ids": [1, 2], "labels": [-100, 2]} for i in range(2)]
    monitor = Monitor(tmp_path, policy, rows, rows, total_steps=3, attempt=1)

    def checkpoint(step, metrics):
        return {
            "state": "available",
            "identity": str(step),
            "metrics": metrics,
            "verification": {"reload_verified": True},
        }

    for step, loss, success, complete in [
        (0, 1.0, True, True),
        (1, 0.2, False, True),
        (2, 0.1, True, False),
    ]:
        check = monitor.check(
            step,
            evaluate=lambda *_, loss=loss: {"eval_loss": loss},
            generate=lambda indices, success=success, complete=complete: [
                {
                    "row": i,
                    "key": str(i),
                    "reference": "same",
                    "passed": success,
                    "tool_call": {
                        "name_correct": success,
                        "arguments_valid": success,
                        "arguments_equal": success,
                    },
                    "status": "completed" if complete else "failed",
                }
                for i in indices
            ],
            save_checkpoint=checkpoint,
        )
        assert check["state"] == "completed"
    assert monitor.data["selected_checkpoint"] == "1:0"
