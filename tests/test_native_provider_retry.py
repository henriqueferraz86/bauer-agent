"""Native provider retries preserve the current turn and its hard budgets."""

import copy
import json
from types import SimpleNamespace

import pytest

from bauer.context_manager import ContextManager
from bauer.openai_client import OpenAIClient
from bauer.provider_retry import ProviderRetryInterrupted
from bauer import provider_retry as retry
from bauer.tool_router import ToolRouter


def tool_message(name="write_file", **args):
    return {"content": "", "tool_calls": [{"id": "call-1", "type": "function", "function": {
        "name": name, "arguments": json.dumps(args),
    }}]}


class ControlledClient(OpenAIClient):
    def __init__(self, responses):
        super().__init__(host="http://unused.invalid", model="controlled")
        self.responses = iter(responses)
        self.payloads = []

    def chat_with_tools(self, model, messages, **kwargs):
        self.payloads.append(copy.deepcopy(messages))
        self.last_usage = {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0.25}
        response = next(self.responses)
        if isinstance(response, BaseException):
            raise response
        return response


@pytest.fixture
def turn(tmp_path, monkeypatch):
    ctx = ContextManager(applied_context=4096, system_prompt="controlled")
    ctx.add_user("execute task")
    router = ToolRouter(workspace=tmp_path)
    delays = []
    def fast_wait(delay, **kwargs):
        delays.append(delay)
        retry.check_provider_retry_interrupt(**kwargs)
    monkeypatch.setattr(retry, "wait_provider_retry", fast_wait)
    monkeypatch.setattr(retry.random, "uniform", lambda *args: 0.0)
    return ctx, router, delays


def test_helper_wait_polls_budget_and_stop_with_bounded_slices(monkeypatch):
    now = [0.0]
    sleeps = []
    def sleep(duration):
        sleeps.append(duration)
        now[0] += duration
    monkeypatch.setattr(retry, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    with pytest.raises(ProviderRetryInterrupted) as raised:
        retry.wait_provider_retry(5, interrupt_check=lambda: "cancelled" if now[0] >= 0.4 else None)
    assert raised.value.reason == "cancelled"
    assert sleeps == [0.2, 0.2]
    now[0] = 0
    sleeps.clear()
    with pytest.raises(ProviderRetryInterrupted) as raised:
        retry.wait_provider_retry(10, budget_exhausted=lambda: now[0] >= 0.2)
    assert raised.value.reason == "budget_exhausted" and sleeps == [0.2]


def test_backoff_is_bounded_with_jitter(monkeypatch):
    monkeypatch.setattr(retry.random, "uniform", lambda *args: 0.75)
    assert retry.retry_delay_s(1) == 5.75
    assert retry.retry_delay_s(2) == 10.75
    assert retry.retry_delay_s(100) == 20
