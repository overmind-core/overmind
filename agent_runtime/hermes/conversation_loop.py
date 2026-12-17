"""Headless extraction of Hermes Agent's conversation and sequential tool loops. See LICENSE."""

import json

from .tool_round import assistant_message, make_tool_result_message, prepare_tool_calls


def run_tool_round(calls, messages, execute, on_error):
    for tc in calls:
        if tc.error and not on_error:
            result = {"error": tc.error}
        else:
            handler = on_error if tc.error else execute
            result = handler(tc)
        if result is None:
            return False
        messages.append(
            make_tool_result_message(
                tc.name, json.dumps(result, ensure_ascii=False, default=str), tc.id
            )
        )
    return True


def run_turn(messages, tools, *, complete, execute, persist, on_error=None):
    """Call receive before provider settlement, then append a result per dispatched tool."""
    staged = None

    def receive(reply, usage):
        nonlocal staged
        if staged is not None:
            raise RuntimeError("The provider already returned a message")
        calls = []
        if reply.get("tool_calls"):
            taken = {tc["id"] for msg in messages for tc in msg.get("tool_calls") or ()}
            calls = prepare_tool_calls(tools, reply["tool_calls"], taken=taken)
        assistant = (
            assistant_message(calls, reply.get("content"))
            if calls
            else {"role": "assistant", "content": reply.get("content")}
        )
        # A failed canonical append ends the turn before any tool side effects.
        if persist(reply, usage, calls) is False:
            return
        messages.append(assistant)
        staged = assistant, calls

    complete(messages, tools, receive)
    if staged is None:
        return False, None
    assistant, calls = staged
    if not calls:
        return False, assistant["content"]
    return run_tool_round(calls, messages, execute, on_error), None


def run_conversation(
    messages, tools, *, complete, execute, persist, on_error=None, max_iterations=None
):
    api_call_count = 0
    while max_iterations is None or api_call_count < max_iterations:
        api_call_count += 1
        proceed, content = run_turn(
            messages, tools, complete=complete, execute=execute, persist=persist, on_error=on_error
        )
        if not proceed:
            return content
    return None
