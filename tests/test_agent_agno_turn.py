"""Chat interativo e ``/loop`` da CLI pelo Agno (plano 069, fase 3)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("agno")

from agno.exceptions import ModelProviderError  # noqa: E402
from agno.metrics import MessageMetrics  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402
from rich.console import Console  # noqa: E402

from bauer.agent import run_agent_session  # noqa: E402
from bauer.tool_router import ToolRouter  # noqa: E402

CONFIG = """model:
  provider: openrouter
  name: m1
runtime:
  cli_default_adapter: agno
loop:
  max_tool_calls: 2
"""


def _texto(conteudo):
    return ModelResponse(role="assistant", content=conteudo,
                         response_usage=MessageMetrics(input_tokens=10, output_tokens=2, total_tokens=12, cost=0.01))


def _escreve(nome, call_id="c1"):
    return ModelResponse(role="assistant", tool_calls=[{"id": call_id, "type": "function", "function": {
        "name": "write_file", "arguments": json.dumps({"path": nome, "content": "oi"})}}])


def _cliente(provider="openrouter"):
    return SimpleNamespace(_provider=provider, host="http://nada.invalid", last_usage=None)


class _Kernel:
    """Kernel mínimo: chama o executor e guarda o que ele devolveu."""

    bus = None
    runs = None

    def __init__(self):
        self.pedidos, self.resultados = [], []

    def execute(self, request, *, executor=None):
        self.pedidos.append(request)
        resultado = executor({"run_id": "run-1"})
        self.resultados.append(resultado)
        return SimpleNamespace(ok=resultado["status"] == "completed", status=resultado["status"],
                               output=resultado.get("output"), error=resultado.get("error"),
                               policy_reason=None, approval_id=None)


@pytest.fixture
def sessao(tmp_path, modelo_agno):
    config = tmp_path / "outro.yaml"
    config.write_text(CONFIG, encoding="utf-8")
    pasta = tmp_path / "ws"
    pasta.mkdir()

    def roda(entradas, *passos, **kwargs):
        modelo_agno.passos = list(passos)
        console = Console(record=True, width=160)
        with patch("builtins.input", side_effect=[*entradas, EOFError]):
            run_agent_session(_cliente(), "m1", 32768, console, ToolRouter(workspace=pasta),
                              config_path=config, **kwargs)
        return console.export_text()

    roda.pasta, roda.modelo = pasta, modelo_agno
    return roda


@pytest.mark.parametrize("com_kernel", [False, True])
def test_conversa_guarda_historico_executa_ferramenta_e_mede_custo(sessao, com_kernel):
    kernel = _Kernel() if com_kernel else None
    tela = sessao(["crie a.txt", "e agora?"], _escreve("a.txt"), _texto("criei o arquivo"), _texto("fim da conversa"),
                  kernel=kernel)

    assert (sessao.pasta / "a.txt").read_text(encoding="utf-8") == "oi"
    assert "write_file" in tela and "criei o arquivo" in tela and "fim da conversa" in tela
    assert "10→2 tok" in tela
    assert "[dim]" not in tela and "[green]" not in tela
    vista = [m.role for m in sessao.modelo.mensagens[-1]]
    assert vista == ["system", "user", "assistant", "tool", "assistant", "user"]
    if kernel:
        assert [p.runtime_adapter for p in kernel.pedidos] == ["agno", "agno"]
        primeiro = kernel.resultados[0]
        assert (primeiro["tool_calls_count"], primeiro["llm_calls_count"]) == (1, 2)
        assert primeiro["cost_estimate"] == pytest.approx(0.01)


def test_fallback_assume_e_fica_na_sessao(sessao):
    caiu = [ModelProviderError("fora do ar", status_code=503)] * 3
    tela = sessao(["oi", "de novo"], *caiu, _texto("resposta do reserva"), _texto("segunda resposta"),
                  fallback_clients=[(_cliente("openai"), "m2")])
    assert "trocando para fallback 1/1" in tela and "segunda resposta" in tela
    assert [(e["provider"], e["model"]) for e in sessao.modelo.specs] == [
        ("openrouter", "m1"), ("openai", "m2"), ("openai", "m2")]


def test_erro_do_provider_nao_derruba_a_sessao_nem_suja_o_historico(sessao):
    tela = sessao(["primeira", "segunda"], ModelProviderError("chave recusada", status_code=401), _texto("ok"))
    assert "chave recusada" in tela and "ok" in tela
    assert [m.role for m in sessao.modelo.mensagens[-1]] == ["system", "user"]


def test_ctrl_c_cancela_so_o_turno(sessao):
    tela = sessao(["primeira", "segunda"], KeyboardInterrupt(), _texto("continuo aqui"))
    assert "[interrompido]" in tela and "continuo aqui" in tela


def test_loop_para_no_teto_de_ferramentas(sessao):
    tela = sessao(["/loop crie arquivos --yolo"], *[_escreve(f"{n}.txt", f"c{n}") for n in range(4)])
    assert sorted(p.name for p in sessao.pasta.glob("*.txt")) == ["0.txt", "1.txt"]
    assert "orçamento do /loop esgotado" in tela


def test_loop_so_termina_depois_da_confirmacao(sessao):
    tela = sessao(["/loop diga oi --yolo"], _texto("feito"), _texto("confirmo"))
    assert "tarefa concluída" in tela and not sessao.modelo.passos
