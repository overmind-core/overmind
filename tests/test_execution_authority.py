import pytest

from overbae.core import decisions, execution_guard
from overbae.core.llms import call_llm, call_llm_tools, stream_llm_tools

pytestmark = pytest.mark.covers("llm-gateway")


def stopped():
    raise execution_guard.ExecutionStoppedError("authority ended")


@pytest.mark.parametrize("transport", ["chat", "tools", "stream", "decision"])
def test_revoked_execution_cannot_submit_to_any_model_transport(fake_llm, transport):
    with execution_guard.guarded(stopped), pytest.raises(execution_guard.ExecutionStoppedError):
        if transport == "chat":
            call_llm("inspect", model="openai/gpt-5-mini")
        elif transport == "decision":
            decisions.post_request({"model": "test"}, remaining=1)
        else:
            function = call_llm_tools if transport == "tools" else stream_llm_tools
            function([{"role": "user", "content": "inspect"}], [], model="openai/gpt-5-mini")
    assert not fake_llm.requests


def test_transport_retry_rechecks_execution_after_provider_wait(fake_llm):
    allowed = True

    def require():
        if not allowed:
            stopped()

    def reject(request):
        nonlocal allowed
        allowed = False
        return True

    fake_llm.fail(reject, status=429, headers={"Retry-After": "0"})
    with execution_guard.guarded(require), pytest.raises(execution_guard.ExecutionStoppedError):
        call_llm("inspect", model="openai/gpt-5-mini", max_attempts=2)
    assert len(fake_llm.requests) == 1
