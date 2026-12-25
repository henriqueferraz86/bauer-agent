"""K03/K04: completed tools survive a later provider failure or fallback."""

import json
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from bauer.cli import app
from bauer.config_loader import BauerConfig, ModelSection
from bauer.context_manager import ContextManager
from bauer.agno_runtime import Governance
from bauer.agno_runtime import continue_governed, run_governed
from bauer.agno_runtime import RunRequest
from bauer.core.runtime.autonomy import BudgetManager
from bauer.core.runtime.run_manager import RunManager
from bauer.openai_client import OpenAIClient, OpenAIClientError
from bauer.tool_router import ToolRouter


class NativeClient(OpenAIClient):
    def __init__(self, *, error_code=400, final=False, cancel_round=None):
        super().__init__(host="http://unused.invalid", model="controlled")
        self.error_code, self.final = error_code, final
        self.calls = 0
        self.cancel_round = cancel_round
        self._provider = "openai"

    def chat_with_tools(self, model, messages, tools, **_kwargs):
        self.calls += 1
        self.last_usage = {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0.4}
        if self.final:
            return {"content": "done", "tool_calls": []}
        if self.calls == 1 or (self.cancel_round and self.calls % 2):
            return {"content": "", "tool_calls": [{"id": "read", "type": "function", "function": {
                "name": "read_file", "arguments": json.dumps({"path": "marker.txt"}),
            }}]}
        if self.cancel_round:
            if self.calls == self.cancel_round * 2:
                raise KeyboardInterrupt("controlled cancellation after tool")
            return {"content": "done", "tool_calls": []}
        raise OpenAIClientError("controlled failure after tool", status_code=self.error_code)


class BridgeClient:
    _provider = "openai"

    def __init__(self, *, error_code=400, final=False, cancel_round=None):
        self.error_code, self.final = error_code, final
        self.calls = 0
        self.cancel_round = cancel_round

    def chat_stream(self, model, messages):
        self.calls += 1
        self.last_usage = {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0.4}
        if self.final:
            yield "done"
        elif self.calls == 1 or (self.cancel_round and self.calls % 2):
            yield json.dumps({"action": "read_file", "args": {"path": "marker.txt"}})
        elif self.cancel_round:
            if self.calls == self.cancel_round * 2:
                raise KeyboardInterrupt("controlled cancellation after tool")
            yield "done"
        else:
            raise OpenAIClientError("controlled failure after tool", status_code=self.error_code)


@pytest.fixture
def turn_kit(tmp_path):
    (tmp_path / "marker.txt").write_text("marker", encoding="utf-8")
    ctx = ContextManager(applied_context=4096, system_prompt="controlled")
    ctx.add_user("read marker")
    return ctx, ToolRouter(workspace=tmp_path)


def _roteiro(cancel_round=None):
    """Agno: cada rodada lê o arquivo e responde; a última chamada falha.

    A chamada interrompida não tem uso conhecido, então só as concluídas contam.
    """
    from agno.exceptions import ModelProviderError
    from agno.metrics import MessageMetrics
    from agno.models.response import ModelResponse

    def passo(**kwargs):
        resposta = ModelResponse(role="assistant", **kwargs)
        resposta.response_usage = MessageMetrics(input_tokens=10, output_tokens=1, total_tokens=11, cost=0.4)
        return resposta

    def tool(n):
        return passo(tool_calls=[{"id": f"call_{n}", "type": "function", "function": {
            "name": "read_file", "arguments": json.dumps({"path": "marker.txt"})}}])

    if cancel_round is None:
        return [tool(1), ModelProviderError("controlled failure after tool", status_code=400)]
    passos = [item for n in range(1, cancel_round) for item in (tool(n), passo(content="done"))]
    return [*passos, tool(cancel_round), KeyboardInterrupt("controlled cancellation after tool")]


def test_cli_real_loop_persists_tools_before_provider_failure(tmp_path, monkeypatch, modelo_agno):
    modelo_agno.passos = _roteiro()
    result, kernel, budget = _invoke_cli(tmp_path, monkeypatch, NativeClient())
    assert result.exit_code == 2, result.output
    run = kernel.runs.list_runs()[0]
    assert run.status == "failed"
    assert run.tool_calls_count == 1
    assert run.llm_calls_count == 2  # a que falhou também conta
    assert run.cost_estimate == pytest.approx(0.4)
    assert budget.status()["daily"]["used_usd"] == pytest.approx(run.cost_estimate)


@pytest.mark.parametrize("cancel_round", [1, 2])
def test_cli_cancellation_persists_partial_usage_and_tools(tmp_path, monkeypatch, modelo_agno, cancel_round):
    modelo_agno.passos = _roteiro(cancel_round)
    result, kernel, budget = _invoke_cli(tmp_path, monkeypatch, NativeClient())
    assert result.exit_code == 130, result.output
    run = kernel.runs.list_runs()[0]
    concluidas = cancel_round * 2 - 1
    assert run.status == "cancelled"
    assert run.tool_calls_count == cancel_round
    assert run.llm_calls_count == concluidas
    assert run.cost_estimate == pytest.approx(concluidas * 0.4)
    assert run.elapsed_seconds > 0
    assert budget.status()["daily"]["used_usd"] == pytest.approx(run.cost_estimate)


def test_cli_round_callback_failure_persists_completed_usage(tmp_path, monkeypatch, modelo_agno):
    def fail_callback(*_args, **_kwargs):
        raise OSError("controlled round callback failure")

    monkeypatch.setattr("bauer.progress_signals.SinaisDeProgresso.rodada", fail_callback)
    modelo_agno.passos = _roteiro(cancel_round=2)
    result, kernel, budget = _invoke_cli(tmp_path, monkeypatch, NativeClient())
    assert result.exit_code == 2
    run = kernel.runs.list_runs()[0]
    assert run.status == "failed"
    assert run.tool_calls_count == 1
    assert run.llm_calls_count == 2
    assert run.cost_estimate == pytest.approx(0.8)
    assert run.error == "controlled round callback failure"
    assert budget.status()["daily"]["used_usd"] == pytest.approx(0.8)


def _invoke_cli(tmp_path, monkeypatch, client):
    (tmp_path / "marker.txt").write_text("marker", encoding="utf-8")
    root = tmp_path / "memory" / "runtime"
    budget = BudgetManager(root=root)
    kernel = Governance(runs=RunManager(root=root), budget=budget, heartbeat_interval_s=0)
    # Nuvem: provider local tem custo zero por definição.
    config = BauerConfig(model=ModelSection(provider="openrouter", name="controlled"))
    monkeypatch.setattr("bauer.commands._runtime._load_or_die", lambda *_a: (config, MagicMock()))
    monkeypatch.setattr("bauer.commands._runtime._build_client", lambda *_a: client)
    router = ToolRouter(workspace=tmp_path)
    monkeypatch.setattr("bauer.commands._runtime._build_router", lambda *_a, **_k: router)
    monkeypatch.setattr("bauer.commands.agent_cmd._build_fallback_clients", lambda *_a, **_k: [])
    monkeypatch.setattr("bauer.agent._build_system_prompt", lambda *_a, **_k: "controlled")
    monkeypatch.setattr("bauer.commands.run_cmd.Path.cwd", lambda: tmp_path)
    monkeypatch.setattr("bauer.agno_runtime.build_governance", lambda *_a, **_k: kernel)
    return CliRunner().invoke(app, ["run", "controlled"]), kernel, budget


@pytest.mark.parametrize("mode", ["execute", "continue", "direct"])
def test_governed_cancel_preserves_partial_executor_metrics(tmp_path, mode):
    budget = BudgetManager(root=tmp_path)
    kernel = Governance(runs=RunManager(root=tmp_path), budget=budget, heartbeat_interval_s=0)
    error = KeyboardInterrupt("controlled cancellation")
    error.partial_metrics = {"output": "partial", "cost_estimate": 0.4,
                             "llm_calls_count": 3, "tool_calls_count": 2,
                             "usage_known": True, "elapsed_seconds": 2.0}

    def interrupted(_payload):
        raise error

    if mode == "continue":
        run, early = kernel.admit(RunRequest(task="controlled", agent_id="test"))
        assert early is None
        result = continue_governed(kernel, run.id, interrupted)
    else:
        result = run_governed(kernel if mode == "execute" else None, interrupted,
                              task="controlled", agent_id="test")
    assert result.status == "cancelled"
    assert result.result["cost_estimate"] == 0.4
    assert result.result["tool_calls_count"] == 2
    assert result.result["llm_calls_count"] == 3
    if mode != "direct":
        run = kernel.runs.get_run(result.run_id)
        assert run.cost_estimate == 0.4
        assert run.tool_calls_count == 2
        assert run.llm_calls_count == 3
        assert run.elapsed_seconds == 2.0
        assert run.usage_known is True
        assert budget.status()["daily"]["used_usd"] == 0.4
