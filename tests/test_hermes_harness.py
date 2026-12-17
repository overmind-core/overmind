import json
from hashlib import sha256

import pytest

from agent_runtime.hermes.conversation_loop import run_conversation
from agent_runtime.hermes.stall_guards import detect_identical_cycle

pytestmark = pytest.mark.covers("state-machines")


def call(name, arguments):
    return {
        "id": "duplicate",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "digest",
            "parameters": {
                "type": "object",
                "required": ["data"],
                "properties": {"data": {"type": "string"}},
                "additionalProperties": False,
            },
        },
    }
]


def test_provider_minted_ids_can_repeat_across_parallel_rounds():
    messages = []
    turns = iter(("ab", "cd"))

    def complete(messages, tools, receive):
        batch = [
            {**call("digest", json.dumps({"data": data})), "id": f"chatcmpl-tool-{i}"}
            for i, data in enumerate(next(turns))
        ]
        receive({"tool_calls": batch}, {})

    run_conversation(
        messages,
        TOOLS,
        complete=complete,
        persist=lambda *_: True,
        execute=lambda tc: tc.parameters["data"],
        max_iterations=2,
    )
    results = [m for m in messages if m["role"] == "tool"]
    assert len({m["tool_call_id"] for m in results}) == 4
    assert [json.loads(m["content"]) for m in results] == list("abcd")


def test_independent_tools_and_replay_pairs_survive_mixed_provider_rounds(tmp_path):
    journal = tmp_path / "rounds.jsonl"
    transcript = [{"role": "user", "content": "Compute digests."}]
    turns = iter(
        [
            {
                "tool_calls": [
                    call("digest", '{"data":"a","data":"b"}'),
                    call("digest", '{"data":"b"}'),
                    call("digest", '{ "data": "b" }'),
                    call("unavailable", "{}"),
                ]
            },
            {"tool_calls": [call("digest", '{"data":"c"}')]},
            {"content": "Finished"},
        ]
    )

    def complete(messages, tools, receive):
        receive(next(turns), {})

    def persist(reply, usage, calls):
        with journal.open("a") as stream:
            stream.write(json.dumps([tc.id for tc in calls]) + "\n")

    def execute(tc):
        assert tc.id in json.loads(journal.read_text().splitlines()[-1])
        return sha256(tc.parameters["data"].encode()).hexdigest()

    assert (
        run_conversation(transcript, TOOLS, complete=complete, persist=persist, execute=execute)
        == "Finished"
    )
    ids = [tc["id"] for msg in transcript for tc in msg.get("tool_calls", [])]
    results = [msg for msg in transcript if msg["role"] == "tool"]
    assert len(set(ids)) == 4 and ids == [msg["tool_call_id"] for msg in results]
    assert [json.loads(results[i]["content"]) for i in (1, 3)] == [
        sha256(data).hexdigest() for data in (b"b", b"c")
    ]
    assert [json.loads(results[i]["content"])["error"]["code"] for i in (0, 2)] == [
        "duplicate_json_property",
        "unknown_tool",
    ]


def test_failed_canonical_append_stops_before_side_effects():
    transcript = []
    run_conversation(
        transcript,
        TOOLS,
        complete=lambda messages, tools, receive: receive(
            {"tool_calls": [call("digest", '{"data":"a"}')]}, {}
        ),
        execute=lambda tc: pytest.fail("unpersisted dispatch"),
        persist=lambda reply, usage, calls: False,
    )
    assert transcript == []


def test_cycle_requires_unchanged_arguments_and_results_on_every_lap():
    lap = [("read", "a"), ("lookup", "b"), ("list", "c"), ("count", "d")]
    assert detect_identical_cycle(lap * 3) == (4, 3)
    assert not detect_identical_cycle(lap * 2 + lap[:3] + [("count", "e")])
