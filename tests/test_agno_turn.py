"""Turno único pelo Agno e ``bauer benchmark run`` (plano 069, fase 2)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("agno")

from agno.models.response import ModelResponse  # noqa: E402

from bauer.core.audit.schemas import BenchmarkScenario  # noqa: E402
from bauer.core.events import EventBus  # noqa: E402
from bauer.core.runtime import RunManager  # noqa: E402
from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter  # noqa: E402
from bauer.core.runtime.agno_turn import run_agno_turn, split_context  # noqa: E402
from bauer.provider_retry import ProviderRetryInterrupted  # noqa: E402


def _tool(nome, **args):
    return ModelResponse(role="assistant", tool_calls=[
        {"id": "c1", "type": "function", "function": {"name": nome, "arguments": json.dumps(args)}}])


def _executor(tmp_path):
    from bauer.commands.benchmark_cmd import _build_executor

    config = tmp_path / "config.yaml"
    config.write_text("model:\n  provider: openrouter\n  name: m1\n", encoding="utf-8")
    models = tmp_path / "models.yaml"
    models.write_text("models: {}\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    return _build_executor(tmp_path / "rt", config, models), ws


def _cenario():
    return BenchmarkScenario(id="c", name="c", prompt="crie ola.txt")


def test_benchmark_executa_pelo_agno_e_correlaciona_a_tool_ao_run(tmp_path, modelo_agno):
    modelo_agno.passos = [_tool("write_file", path="ola.txt", content="oi"), ModelResponse(role="assistant", content="feito")]
    execute, ws = _executor(tmp_path)
    run = RunManager(root=tmp_path / "rt").get_run(execute(_cenario(), ws))
    assert (run.status, run.runtime_adapter, run.output, run.tool_calls_count) == (
        "completed", "agno", {"response": "feito"}, 1)
    assert (ws / "ola.txt").read_text(encoding="utf-8") == "oi"
    tipos = {e.event_type for e in EventBus(root=tmp_path / "rt").list_events(run_id=run.id)}
    assert any("tool" in t for t in tipos), tipos
    assert (modelo_agno.specs[0]["provider"], modelo_agno.specs[0]["model"]) == ("openrouter", "m1")


def test_benchmark_registra_a_falha_com_o_motivo(tmp_path, modelo_agno):
    modelo_agno.passos = [RuntimeError("provider caiu")]
    execute, ws = _executor(tmp_path)
    run = RunManager(root=tmp_path / "rt").get_run(execute(_cenario(), ws))
    assert run.status == "failed"
    assert "provider caiu" in run.error


def _turno(tmp_path, payload):
    from bauer.config_loader import BauerConfig
    from bauer.tool_router import ToolRouter

    cfg = BauerConfig.model_validate({"model": {"provider": "openrouter", "name": "m1"}})
    return run_agno_turn(cfg, ToolRouter(workspace=tmp_path), SimpleNamespace(get_payload=lambda: payload),
                         run_id="r", session_id="s", agent_id="a", user_id="u", runtime_root=tmp_path / "rt")


def test_instrucoes_e_tarefa_chegam_separadas_ao_modelo(tmp_path, modelo_agno):
    modelo_agno.passos = [ModelResponse(role="assistant", content="ok")]
    assert _turno(tmp_path, [{"role": "system", "content": "REGRA"}, {"role": "user", "content": "TAREFA"}]) == ("ok", [])
    papeis = {m.role: str(m.content) for m in modelo_agno.mensagens[0]}
    assert "REGRA" in papeis["system"] and "TAREFA" not in papeis["system"]
    assert papeis["user"] == "TAREFA"


@pytest.mark.parametrize("erro,motivo", [
    ("kill_switch ativo", "kill_switch"), ("budget_exhausted", "budget_exhausted"), ("", "cancelled")])
def test_cancelamento_sobe_como_interrupcao(tmp_path, monkeypatch, erro, motivo):
    monkeypatch.setattr(AgnoRuntimeAdapter, "run_agent", lambda self, req: {"status": "cancelled", "error": erro})
    with pytest.raises(ProviderRetryInterrupted, match=motivo):
        _turno(tmp_path, [{"role": "user", "content": "x"}])


@pytest.mark.parametrize("payload", [
    [],
    [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}],
    [{"role": "user", "content": [{"type": "image_url"}]}],
])
def test_contexto_que_seria_achatado_e_recusado(payload):
    with pytest.raises(ValueError, match="uma mensagem de usuário"):
        split_context(payload)


def test_modo_declarado_do_agno_bate_com_o_que_ele_executa(tmp_path, modelo_agno):
    """O prompt pede tool calls estruturados. A escrita no texto só vale se for uma
    chamada inteira de tool conhecida; dentro de uma explicação não executa."""
    from bauer.runtime_capability import NATIVO, modo_do_motor_agno

    pedido = [{"role": "user", "content": "crie ola.txt"}]
    args = {"path": "ola.txt", "content": "oi"}
    modelo_agno.passos = [ModelResponse(role="assistant", content="Use " + json.dumps({"action": "write_file", "args": args}))]
    try:
        _turno(tmp_path, pedido)
    except RuntimeError:
        pass  # recusar com erro também é não executar
    assert not (tmp_path / "ola.txt").exists()

    modelo_agno.passos = [_tool("write_file", **args), ModelResponse(role="assistant", content="ok")]
    _turno(tmp_path, pedido)
    assert (tmp_path / "ola.txt").exists()
    assert modo_do_motor_agno() == NATIVO
