"""``bauer run`` pelo Agno de ponta a ponta, com modelo roteirizado (plano 069)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("agno")

from agno.exceptions import ModelProviderError  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402
from typer.testing import CliRunner  # noqa: E402

from bauer.cli import app  # noqa: E402
from bauer.config_loader import BauerConfig  # noqa: E402
from bauer.context_manager import ContextManager  # noqa: E402
from bauer.core.runtime.agno_turn import AgnoTurnError, fallback_targets, run_agno_round  # noqa: E402
from bauer.cost_meter import cost_sink  # noqa: E402
from bauer.execution_control import ExecutionControl  # noqa: E402
from bauer.provider_retry import ProviderRetryInterrupted  # noqa: E402
from bauer.tool_router import ToolRouter  # noqa: E402

RESERVA = [("openai", "m2")]


def _texto(conteudo):
    return ModelResponse(role="assistant", content=conteudo)


def _tool(nome, call_id="call_1", **args):
    return ModelResponse(role="assistant", tool_calls=[
        {"id": call_id, "type": "function", "function": {"name": nome, "arguments": json.dumps(args)}}])


def _escreve(nome, call_id="call_1"):
    return _tool("write_file", call_id, path=nome, content="oi")


@pytest.fixture
def rodada(tmp_path, modelo_agno):
    cfg = BauerConfig.model_validate({"model": {"provider": "openrouter", "name": "m1"}})
    ctx = ContextManager(applied_context=32768, system_prompt="REGRA")
    router = ToolRouter(workspace=tmp_path)

    def roda(*passos, fallbacks=()):
        modelo_agno.passos = list(passos)
        return run_agno_round(cfg, router, ctx, provider="openrouter", model="m1", fallbacks=list(fallbacks),
                              run_id="r1", agent_id="a", user_id="u", runtime_root=tmp_path / "rt")

    roda.ctx, roda.modelo, roda.pasta = ctx, modelo_agno, tmp_path
    return roda


def _papeis(mensagens):
    return [m.role for m in mensagens]


# ─── histórico ───────────────────────────────────────────────────────────────


def test_a_rodada_seguinte_enxerga_a_conversa_e_as_tools_anteriores(rodada):
    rodada.ctx.add_user("crie a.txt")
    texto, log = rodada(_escreve("a.txt"), _texto("criei"))
    assert (texto, [t["tool"] for t in log]) == ("criei", ["write_file"])
    rodada.ctx.add_user("e agora?")
    assert rodada(_texto("fim")) == ("fim", [])

    vista = rodada.modelo.mensagens[-1]
    assert _papeis(vista) == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert "REGRA" in str(vista[0].content)
    assert vista[2].tool_calls[0]["id"] == vista[3].tool_call_id == "call_1"
    assert [m["role"] for m in rodada.ctx.messages] == ["user", "assistant", "tool", "assistant", "user", "assistant"]


def test_rodada_nao_grava_uma_segunda_copia_da_conversa(rodada):
    rodada.ctx.add_user("oi")
    rodada(_texto("ola"))
    assert not (rodada.pasta / "rt" / "agno" / "sessions.db").exists()


# ─── fallback de provider ────────────────────────────────────────────────────


@pytest.mark.parametrize("status", [429, 503])
def test_provider_indisponivel_cai_para_o_proximo(rodada, status):
    rodada.ctx.add_user("oi")
    falhas = [ModelProviderError("falhou aqui", status_code=status) for _ in range(3)]
    texto, _ = rodada(*falhas, _texto("ok"), fallbacks=RESERVA)
    assert texto == "ok"
    # Espera e repete duas vezes no mesmo provider antes de trocar.
    assert len(rodada.modelo.mensagens) == 4
    assert [(s["provider"], s["model"]) for s in rodada.modelo.specs] == [("openrouter", "m1"), ("openai", "m2")]


def test_falha_passageira_continua_no_mesmo_provider_sem_repetir_a_acao(rodada, monkeypatch):
    esperas = []
    monkeypatch.setattr("bauer.provider_retry.wait_provider_retry", lambda s, **k: esperas.append(s))
    monkeypatch.setattr("bauer.provider_retry.retry_delay_s", lambda n: 5.0 * n)
    rodada.ctx.add_user("crie a.txt")
    texto, log = rodada(_escreve("a.txt"), ModelProviderError("caiu", status_code=503), _texto("pronto"),
                        fallbacks=RESERVA)
    assert (texto, [t["tool"] for t in log], esperas) == ("pronto", ["write_file"], [5.0])
    assert {s["model"] for s in rodada.modelo.specs} == {"m1"}


def test_cancelar_durante_a_espera_nao_chama_o_provider_de_novo(rodada):
    motivo = []

    def espera(_s, *, interrupt_check=None, **_k):
        motivo.append("cancelled")
        from bauer.provider_retry import check_provider_retry_interrupt
        check_provider_retry_interrupt(interrupt_check=interrupt_check)

    rodada.ctx.add_user("crie a.txt")
    controle = ExecutionControl(check_callback=lambda: motivo[-1] if motivo else None)
    with pytest.MonkeyPatch.context() as mp, controle.activate():
        mp.setattr("bauer.provider_retry.wait_provider_retry", espera)
        with pytest.raises(ProviderRetryInterrupted) as exc:
            rodada(_escreve("a.txt"), ModelProviderError("caiu", status_code=503), _texto("nunca"), fallbacks=RESERVA)
    assert exc.value.reason == "cancelled"
    assert [t["tool"] for t in exc.value.partial_tool_log] == ["write_file"]
    assert len(rodada.modelo.specs) == 1


def test_atividade_ao_vivo_mostra_a_ferramenta_e_a_espera(rodada):
    from bauer.delta_stream import reset_sink, set_sink

    class Painel:
        visto = []
        on_delta = lambda self, texto, **_: self.visto.append(texto)  # noqa: E731
        on_round = lambda self: self.visto.append("nova")  # noqa: E731
        on_tool = lambda self, nome: self.visto.append(nome)  # noqa: E731
        on_retry = lambda self, tentativa, espera: self.visto.append(f"espera {tentativa}")  # noqa: E731

    token = set_sink(Painel())
    try:
        rodada.ctx.add_user("crie a.txt")
        rodada(_escreve("a.txt"), ModelProviderError("caiu", status_code=503), _texto("pronto"))
    finally:
        reset_sink(token)
    assert Painel.visto == ["write_file", "nova", "espera 1", "nova", "pronto"]


def test_chamada_que_falhou_entra_na_conta_como_uso_desconhecido(rodada):
    vistas = []
    token = cost_sink.set(lambda provider, model, uso, custo: vistas.append(bool(uso)))
    try:
        rodada.ctx.add_user("oi")
        rodada(ModelProviderError("caiu", status_code=503), _texto("ok"))
    finally:
        cost_sink.reset(token)
    assert len(vistas) == 2


def test_provider_inalcancavel_troca_depois_das_novas_tentativas(rodada):
    """Conexão recusada não traz status HTTP; o classificador só manda repetir."""
    import httpx

    rodada.ctx.add_user("oi")
    recusada = [httpx.ConnectError("[Errno 111] Connection refused")] * 3
    assert rodada(*recusada, _texto("ok"), fallbacks=RESERVA) == ("ok", [])


def test_janela_estourada_comprime_e_tenta_o_mesmo_modelo(rodada, monkeypatch):
    comprimidas = []
    monkeypatch.setattr(rodada.ctx, "force_compress", lambda: comprimidas.append(1) or True)
    rodada.ctx.add_user("oi")
    estouro = ModelProviderError("maximum context length is 9000 tokens", status_code=400)
    assert rodada(estouro, _texto("ok"), fallbacks=RESERVA) == ("ok", [])
    assert comprimidas == [1]
    assert {e["model"] for e in rodada.modelo.specs} == {"m1"}


def test_erro_definitivo_nao_gasta_o_fallback_e_leva_o_status(rodada):
    rodada.ctx.add_user("oi")
    with pytest.raises(AgnoTurnError, match="falhou aqui") as exc:
        rodada(ModelProviderError("falhou aqui", status_code=401), fallbacks=RESERVA)
    assert exc.value.status_code == 401
    assert len(rodada.modelo.specs) == 1


def test_fallback_sabe_o_que_o_primeiro_ja_executou(rodada):
    rodada.ctx.add_user("crie a.txt")
    falhas = [ModelProviderError("caiu", status_code=503) for _ in range(3)]
    _, log = rodada(_escreve("a.txt"), *falhas, _texto("pronto"), fallbacks=RESERVA)
    assert [t["tool"] for t in log] == ["write_file"]
    assert rodada.modelo.specs[-1]["model"] == "m2"
    assert _papeis(rodada.modelo.mensagens[-1]) == ["system", "user", "assistant", "tool"]


def test_falha_final_leva_as_tools_ja_executadas(rodada):
    rodada.ctx.add_user("crie a.txt")
    with pytest.raises(AgnoTurnError) as exc:
        rodada(_escreve("a.txt"), ModelProviderError("caiu", status_code=400))
    assert [t["tool"] for t in exc.value.partial_tool_log] == ["write_file"]


def test_alvos_de_fallback_sem_repetidos_nem_o_principal():
    itens = [{"provider": p, "name": n} for p, n in (("a", "1"), ("b", "2"), ("b", "2"), ("", "x"))]
    assert fallback_targets(SimpleNamespace(model=SimpleNamespace(fallback_models=itens)), ("a", "1")) == [("b", "2")]


# ─── resposta vazia ──────────────────────────────────────────────────────────


def test_resposta_vazia_tem_uma_segunda_chance(rodada):
    rodada.ctx.add_user("oi")
    assert rodada(_texto(""), _texto("agora sim"))[0] == "agora sim"
    rodada.ctx.add_user("oi")
    assert rodada(_texto(""), _texto(""))[0] == ""


# ─── limites dentro da rodada ────────────────────────────────────────────────


def test_teto_de_tools_para_no_meio_da_rodada(rodada):
    controle = ExecutionControl()
    controle.max_tool_calls = 1
    rodada.ctx.add_user("crie dois")
    with controle.activate(), pytest.raises(ProviderRetryInterrupted, match="budget_exhausted"):
        rodada(_escreve("a.txt"), _escreve("b.txt", "call_2"), _texto("fim"))
    assert (rodada.pasta / "a.txt").exists()
    assert not (rodada.pasta / "b.txt").exists()


@pytest.mark.parametrize("motivo", ["budget_exhausted", "kill_switch"])
def test_limite_atingido_no_meio_da_rodada_interrompe(rodada, motivo):
    """Tempo, custo ou kill-switch mudam enquanto a rodada está em curso."""
    controle = ExecutionControl(check_callback=lambda: motivo if (rodada.pasta / "a.txt").exists() else None)
    rodada.ctx.add_user("crie dois")
    with controle.activate(), pytest.raises(ProviderRetryInterrupted) as exc:
        rodada(_escreve("a.txt"), _escreve("b.txt", "call_2"), _texto("fim"))
    assert exc.value.reason == motivo
    assert not (rodada.pasta / "b.txt").exists()


# ─── custo ───────────────────────────────────────────────────────────────────


def test_custo_das_chamadas_concluidas_sobrevive_a_falha(rodada):
    from agno.metrics import MessageMetrics

    com_uso = _escreve("a.txt")
    com_uso.response_usage = MessageMetrics(input_tokens=100, output_tokens=20, total_tokens=120)
    usos = []
    token = cost_sink.set(lambda provider, model, usage, custo: usos.append((provider, model, usage)))
    try:
        rodada.ctx.add_user("crie a.txt")
        with pytest.raises(AgnoTurnError):
            rodada(com_uso, ModelProviderError("caiu", status_code=400))
    finally:
        cost_sink.reset(token)
    assert len(usos) == 2 and usos[1][2] == {}  # a que falhou, sem uso informado
    assert usos[0][:2] == ("openrouter", "m1")
    assert (usos[0][2]["prompt_tokens"], usos[0][2]["completion_tokens"]) == (100, 20)


# ─── comando completo ────────────────────────────────────────────────────────


@pytest.fixture
def comando(tmp_path, monkeypatch, modelo_agno):
    config = tmp_path / "config.yaml"
    config.write_text("model:\n  provider: openrouter\n  name: m1\n", encoding="utf-8")
    models = tmp_path / "models.yaml"
    models.write_text("models: {}\n", encoding="utf-8")
    projeto = tmp_path / "projeto"
    projeto.mkdir()
    monkeypatch.chdir(projeto)

    def roda(*passos, args=()):
        modelo_agno.passos = list(passos)
        return CliRunner().invoke(app, ["run", "crie a.txt", "--config", str(config), "--models", str(models), *args])

    roda.projeto, roda.modelo = projeto, modelo_agno
    return roda


def _run(projeto):
    from bauer.core.runtime import RunManager

    return RunManager(root=projeto / "memory" / "runtime").list_runs()[0]


def test_comando_conclui_com_veredito_e_registra_agno(comando):
    result = comando(_escreve("a.txt"), _texto("criei"), _texto("nada mais a fazer"),
                     _texto("RESULTADO: CONCLUIDO"))
    assert result.exit_code == 0, result.output
    assert (comando.projeto / "a.txt").exists()
    run = _run(comando.projeto)
    assert (run.status, run.runtime_adapter, run.tool_calls_count) == ("completed", "agno", 1)


def test_comando_com_objetivo_pendente_sai_com_2(comando):
    result = comando(_texto("tentei"), _texto("RESULTADO: PENDENTE"))
    assert result.exit_code == 2, result.output
    assert _run(comando.projeto).status == "failed"


def test_comando_para_no_teto_de_tools_dentro_da_rodada(comando):
    result = comando(_escreve("a.txt"), _escreve("b.txt", "call_2"), _texto("fim"), args=("--max-tool-calls", "1"))
    assert result.exit_code == 2, result.output
    assert not (comando.projeto / "b.txt").exists()


def test_teto_de_custo_para_no_meio_da_rodada(comando):
    from agno.metrics import MessageMetrics

    cara = _escreve("a.txt")
    cara.response_usage = MessageMetrics(input_tokens=10, output_tokens=1, total_tokens=11, cost=0.05)
    result = comando(cara, _escreve("b.txt", "call_2"), _texto("fim"), args=("--max-cost", "0.01"))
    assert result.exit_code == 2, result.output
    assert not (comando.projeto / "a.txt").exists()
    assert _run(comando.projeto).cost_estimate == pytest.approx(0.05)


def test_ctrl_c_durante_o_modelo_sai_com_130(comando):
    result = comando(KeyboardInterrupt())
    assert result.exit_code == 130, result.output
    assert _run(comando.projeto).status == "cancelled"


def test_tool_que_estoura_o_tempo_vira_erro_e_nao_encerra_o_run(tmp_path, monkeypatch):
    import threading

    from bauer import tool_router as tr
    from bauer.tool_router import ToolError

    router = ToolRouter(workspace=tmp_path)
    solta = threading.Event()
    monkeypatch.setitem(router._tools["list_dir"], "fn", lambda args: solta.wait(5) and "")
    monkeypatch.setitem(tr._TOOL_TIMEOUTS, "list_dir", 0.1)
    controle = ExecutionControl()
    controle.tool_timeout_cancels = False
    try:
        with controle.activate():
            try:
                resultado = router.execute({"action": "list_dir", "args": {"path": "."}})
            except ToolError as exc:
                resultado = str(exc)
    finally:
        solta.set()
    assert "timeout" in str(resultado)
    assert controle.check() is None


@pytest.mark.parametrize("status,troca", [(503, True), (401, False)])
def test_status_http_real_decide_o_fallback(tmp_path, monkeypatch, status, troca):
    """Sem modelo falso: o status sai do servidor e atravessa o SDK do Agno."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from agno.models.openai.like import OpenAILike

    from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter

    class Provedor(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            modelo = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["model"]
            if modelo == "m1":
                corpo, codigo, tipo = b'{"error": {"message": "falhou aqui"}}', status, "application/json"
            else:
                pedaco = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": modelo, "choices": [
                    {"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
                corpo = f"data: {json.dumps(pedaco)}\n\ndata: [DONE]\n\n".encode()
                codigo, tipo = 200, "text/event-stream"
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def log_message(self, *args):
            pass

    servidor = HTTPServer(("127.0.0.1", 0), Provedor)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    monkeypatch.setattr(AgnoRuntimeAdapter, "_build_model", lambda self, spec: OpenAILike(
        id=spec["model"], base_url=f"http://127.0.0.1:{servidor.server_port}", api_key="x", max_retries=0))
    cfg = BauerConfig.model_validate({"model": {"provider": "openrouter", "name": "m1"}})
    ctx = ContextManager(applied_context=32768)
    ctx.add_user("oi")

    def roda():
        return run_agno_round(cfg, ToolRouter(workspace=tmp_path), ctx, provider="openrouter", model="m1",
                              fallbacks=RESERVA, run_id="r", agent_id="a", user_id="u")

    try:
        if troca:
            assert roda() == ("ok", [])
        else:
            with pytest.raises(AgnoTurnError) as exc:
                roda()
            assert exc.value.status_code == status
    finally:
        servidor.shutdown()
        servidor.server_close()


def test_resposta_da_rodada_nao_traz_a_narracao_entre_ferramentas(comando):
    chamada = _escreve("a.txt")
    chamada.content = "Vou gravar."
    result = comando(chamada, _texto("Feito.\nRESULTADO: CONCLUIDO"), _texto("Feito.\nRESULTADO: CONCLUIDO"))
    assert result.exit_code == 0, result.output
    assert "Vou gravar." not in result.output


def test_rodada_com_tools_e_texto_pede_o_veredito_antes_da_proxima(comando, modelo_agno):
    result = comando(_escreve("a.txt"), _texto("Gravei o arquivo."), _texto("RESULTADO: CONCLUIDO"))
    assert result.exit_code == 0, result.output
    ultima = modelo_agno.mensagens[-1][-1]
    assert ultima.role == "user" and "RESULTADO:" in ultima.content
