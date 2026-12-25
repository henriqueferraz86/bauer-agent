"""Cooperative cancellation stops subsequent effects and preserves custody."""

from __future__ import annotations

import json
import threading
import time
from contextvars import copy_context

import pytest

from bauer.context_manager import ContextManager
from bauer.execution_control import ExecutionControl, ExecutionControlError, current_control
from bauer.openai_client import OpenAIClient
from bauer.provider_retry import ProviderRetryInterrupted
from bauer.tool_router import ToolRouter


class Native(OpenAIClient):
    def __init__(self, responses):
        super().__init__(host="http://unused.invalid", model="fake")
        self.responses = iter(responses)
        self.calls = 0

    def chat_with_tools(self, model, messages, **kwargs):
        self.calls += 1
        response = next(self.responses)
        if callable(response):
            return response()
        if isinstance(response, Exception):
            raise response
        return response


def native_batch(*names):
    return {"content": "", "tool_calls": [
        {"id": f"call-{number}", "type": "function", "function": {
            "name": name, "arguments": json.dumps({})}}
        for number, name in enumerate(names)
    ]}


def context():
    ctx = ContextManager(applied_context=4096, system_prompt="test")
    ctx.add_user("do the task")
    return ctx


def test_control_identity_scope_and_fail_closed_governance():
    first = ExecutionControl("r1", "s1")
    second = ExecutionControl("r2", "s2")
    assert current_control() is None
    with first.activate():
        assert current_control() is first
        with second.activate():
            assert current_control() is second
        assert current_control() is first
    assert current_control() is None
    failed = ExecutionControl(check_callback=lambda: (_ for _ in ()).throw(OSError("store unavailable")))
    with pytest.raises(ExecutionControlError) as error:
        failed.checkpoint()
    assert isinstance(error.value.__cause__, OSError)


def test_checkpoint_observes_stop_requested_by_another_process(tmp_path):
    from bauer.tool_gateway_endpoint import ToolCallLedger

    ledger = ToolCallLedger(tmp_path / "gateway.db")
    assert ledger.claim("token", "digest", run_id="run", remote_run_id="remote", tool_call_id="call")
    assert not ledger.request_stop(run_id="run", reason="cancel")
    control = ExecutionControl(run_id="run", effect_barrier=ledger)

    with pytest.raises(ProviderRetryInterrupted) as raised:
        control.checkpoint()

    assert raised.value.reason == "cancelled"


@pytest.mark.parametrize("reason", ["cancelled", "kill_switch", "budget_exhausted"])
def test_stop_reason_never_turns_into_tool_error(reason, tmp_path):
    control = ExecutionControl(check_callback=lambda: reason)
    router = ToolRouter(tmp_path)
    with control.activate(), pytest.raises(ProviderRetryInterrupted) as raised:
        router.execute({"action": "write_file", "args": {"path": "never.txt", "content": "x"}})
    assert raised.value.reason == reason
    assert not (tmp_path / "never.txt").exists()


def test_cancel_inside_auxiliary_stream_propagates_and_records_cost(monkeypatch):
    from bauer.auxiliary_client import call_aux_text
    from bauer.channel_governance import TurnMetrics
    control = ExecutionControl()
    recorder = TurnMetrics()
    class Client:
        last_usage = None
        def chat_stream(self, *args):
            self.last_usage = {"prompt_tokens": 10, "completion_tokens": 1, "cost": .1}
            yield "first"
            control.request_cancel()
            yield "second"
    monkeypatch.setattr("bauer.auxiliary_client.get_text_auxiliary_client", lambda *a: (Client(), "fake"))
    with control.activate(), recorder.context("s", "r"), pytest.raises(ProviderRetryInterrupted):
        call_aux_text("approval_model", [])
    assert recorder.result()["llm_calls_count"] == 1


def test_router_checks_again_after_policy_approval_even_when_policy_was_allowed(tmp_path, monkeypatch):
    control = ExecutionControl()
    router = ToolRouter(tmp_path, policy_enabled=True)
    def approve(*args):
        control.request_cancel()
        return True
    monkeypatch.setattr(router, "_evaluate_runtime_policy", approve)
    with control.activate(), pytest.raises(ProviderRetryInterrupted):
        router.execute({"action": "write_file", "args": {"path": "never.txt", "content": "x"}})
    assert not (tmp_path / "never.txt").exists()


def test_tool_limit_allows_exactly_the_reserved_number(tmp_path):
    control = ExecutionControl()
    control.max_tool_calls = 1
    router = ToolRouter(tmp_path)
    with control.activate():
        assert router.execute({"action": "calculate", "args": {"expression": "1+1"}})
        with pytest.raises(ProviderRetryInterrupted, match="budget_exhausted"):
            router.execute({"action": "write_file", "args": {"path": "never.txt", "content": "x"}})
    assert control.tool_calls == 1
    assert not (tmp_path / "never.txt").exists()


def test_registered_processes_are_terminated_for_cancel_and_late_registration():
    control = ExecutionControl()
    process, calls = object(), []
    control.register_process(process, lambda: calls.append("first"))
    control.request_cancel()
    control.close()
    assert calls == ["first"]
    control.unregister_process(process)
    control.register_process(object(), lambda: calls.append("late"))
    control.close()
    assert calls == ["first", "late"]


def test_close_without_cancellation_leaves_background_process_running():
    # A deliberately detached background process (process action=start,
    # run_command background=True) must survive the turn that created it —
    # close() only settles cleanup a real cancellation already requested.
    control = ExecutionControl()
    calls = []
    control.register_process(object(), lambda: calls.append("killed"))
    control.close()
    assert calls == []
    assert control.check() is None


def test_execution_control_propagates_only_when_context_is_copied():
    control = ExecutionControl("run", "session")
    observed = []
    with control.activate():
        inherited = copy_context()
        worker = threading.Thread(target=lambda: inherited.run(lambda: observed.append(current_control())))
        worker.start()
        worker.join()
    assert observed == [control]


def test_approval_wait_pauses_only_generation_timeout():
    control = ExecutionControl()
    done = threading.Event()
    returned = threading.Event()
    result = []

    def wait():
        result.append(control.wait_for_generation(done, 0.08))
        returned.set()

    worker = threading.Thread(target=wait)
    worker.start()
    time.sleep(0.02)
    assert control.begin_approval_wait("approval-1", "digest-1", "deadline")
    assert control.approval_wait_active
    assert control.approval_wait_id == "approval-1"
    assert control.approval_wait_digest == "digest-1"
    assert control.approval_wait_deadline == "deadline"
    time.sleep(0.12)
    assert not returned.is_set()
    assert not control.end_approval_wait("another-approval")
    assert control.end_approval_wait("approval-1")
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert result == [False]
    assert not control.approval_wait_active


def test_approval_wait_registration_is_idempotent_and_single_owner():
    control = ExecutionControl()
    assert not control.begin_approval_wait("", "digest")
    assert control.begin_approval_wait("approval-1", "digest-1")
    assert control.begin_approval_wait("approval-1", "digest-1")
    assert not control.begin_approval_wait("approval-2", "digest-2")
    assert control.end_approval_wait("approval-1")
