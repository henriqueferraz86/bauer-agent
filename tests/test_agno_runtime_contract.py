"""Contrato do SDK Agno de que a governança do plano 069 depende (fase 0).

Fixa o comportamento medido na versão travada em ``uv.lock``. Se uma atualização
do Agno quebrar um destes testes, reveja ``plans/adr/002-agno-runtime-unico.md``
antes de ajustar o teste: a garantia correspondente pode ter mudado.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("agno")

from agno.agent import Agent  # noqa: E402
from agno.db.sqlite import SqliteDb  # noqa: E402
from agno.exceptions import CheckTrigger, InputCheckError, OutputCheckError  # noqa: E402

_PATH = Path(__file__).resolve().parent.parent / "experiments" / "agno_fase0" / "probes.py"
_spec = importlib.util.spec_from_file_location("agno_fase0_probes", _PATH)
probes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probes)


def _run(tmp_path, stream, **kw):
    log = tmp_path / "log"
    agent = Agent(model=probes.Falso(["ola"], log), db=SqliteDb(db_file=str(tmp_path / "a.db")), telemetry=False, **kw)
    if stream:
        list(agent.run("oi", stream=True, stream_events=True, run_id="r"))
    else:
        agent.run("oi", run_id="r")
    return probes.chamadas(log), probes.status_no_banco(tmp_path / "a.db", "r")


def _quebra(run_input):
    raise RuntimeError("policy fora do ar")


@pytest.mark.parametrize("stream", [False, True])
def test_input_check_error_impede_a_chamada_ao_modelo(tmp_path, stream):
    def bloqueia(run_input):
        raise InputCheckError("kill-switch", check_trigger=CheckTrigger.INPUT_NOT_ALLOWED)

    assert _run(tmp_path, stream, pre_hooks=[bloqueia]) == (0, "ERROR")


@pytest.mark.parametrize("stream", [False, True])
def test_hook_do_agno_falha_aberto_e_o_wrapper_fecha(tmp_path, stream):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    # Comportamento do SDK: erro comum no hook é só logado e o modelo é chamado.
    assert _run(tmp_path / "a", stream, pre_hooks=[_quebra]) == (1, "COMPLETED")
    assert _run(tmp_path / "b", stream, pre_hooks=[probes.fecha(_quebra)]) == (0, "ERROR")


@pytest.mark.parametrize("stream", [False, True])
def test_output_check_error_nao_termina_como_completed(tmp_path, stream):
    def reprova(run_output):
        raise OutputCheckError("gate", check_trigger=CheckTrigger.OUTPUT_NOT_ALLOWED)

    assert _run(tmp_path, stream, post_hooks=[reprova]) == (1, "ERROR")


def test_aprovacao_sobrevive_a_outra_instancia_do_agente(tmp_path):
    pausado = probes._agente_aprovacao(tmp_path).run("apague x", run_id="r", session_id="s")
    assert pausado.status.value == "PAUSED"
    assert not (tmp_path / "efeitos").exists()

    outro = probes._agente_aprovacao(tmp_path)
    salvo = outro.get_run_output(run_id="r", session_id="s")
    for req in salvo.active_requirements:
        req.confirm()
    assert outro.continue_run(run_id="r", session_id="s", requirements=salvo.requirements).status.value == "COMPLETED"
    assert (tmp_path / "efeitos").read_text().split() == ["x"]


def test_cancelamento_no_hook_de_tool_interrompe_o_laco(tmp_path):
    agent = probes._agente_lento(tmp_path, hook=True)
    for n, _ in enumerate(agent.run("va", stream=True, stream_events=True, run_id="contrato-cancel", session_id="s")):
        if n == 6:
            Agent.cancel_run("contrato-cancel")
    saida = agent.get_run_output(run_id="contrato-cancel", session_id="s")
    gastas = probes.chamadas(tmp_path / "log")
    assert saida.status.value == "CANCELLED"
    assert gastas < 10
    # Limitação do SDK: cancelar no meio do stream descarta o uso da chamada em
    # voo. O custo oficial precisa vir do cost_meter do Bauer, não de RunOutput.
    perdidas = gastas - saida.metrics.total_tokens // 110
    assert 0 <= perdidas <= 1
