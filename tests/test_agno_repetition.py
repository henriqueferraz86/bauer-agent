"""Sprint 91: proteção contra repetição no Agno, com o SDK real e modelo roteirizado."""

from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("agno")

from agno.exceptions import RunCancelledException, StopAgentRun  # noqa: E402
from agno.models.response import ModelResponse  # noqa: E402

from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter  # noqa: E402
from bauer.core.runtime.agno_repetition import LOOP_STOPPED, RepetitionGuard  # noqa: E402
from bauer.tool_router import ToolError, ToolRouter  # noqa: E402


@pytest.fixture
def turno(tmp_path, monkeypatch, modelo_agno):
    """Roda um turno; ``turno.reais`` são as chamadas que chegaram ao ToolRouter."""
    (tmp_path / "a.txt").write_text("primeiro", encoding="utf-8")
    router = ToolRouter(workspace=tmp_path)
    reais: list[str] = []
    original = router.execute_native_call

    def conta(nome, args):
        reais.append(nome)
        return original(nome, args)

    monkeypatch.setattr(router, "execute_native_call", conta)

    def roda(*chamadas, tools=("read_file", "write_file", "list_dir"), run_id="r1"):
        passos = []
        for n, lote in enumerate(chamadas):
            if isinstance(lote, str):
                passos.append(ModelResponse(role="assistant", content=lote))
                continue
            lote = lote if isinstance(lote, list) else [lote]
            passos.append(ModelResponse(role="assistant", tool_calls=[
                {"id": f"c{n}_{k}", "type": "function",
                 "function": {"name": nome, "arguments": json.dumps(args)}}
                for k, (nome, args) in enumerate(lote)]))
        modelo_agno.passos = [*passos, ModelResponse(role="assistant", content="fim")]
        adapter = AgnoRuntimeAdapter(
            adapter_config={"workspace": str(tmp_path), "db_file": str(tmp_path / "s.db")}, tool_router=router)
        return adapter.run_agent({"run_id": run_id, "session_id": "s", "task": "x", "agent_spec": {
            "id": "a", "provider": "openrouter", "model": "m", "tools": list(tools)}})

    roda.reais, roda.modelo, roda.pasta = reais, modelo_agno, tmp_path
    return roda


def _resultados(turno) -> list[str]:
    return [str(m.content) for m in turno.modelo.mensagens[-1] if m.role == "tool"]


LER = ("read_file", {"path": "a.txt"})


def test_leitura_identica_nao_executa_de_novo(turno):
    result = turno(LER, LER)
    assert result["output"] == "fim"
    assert turno.reais == ["read_file"]
    primeira, segunda = _resultados(turno)
    assert "primeiro" in primeira and "[dedup]" not in primeira
    assert segunda.startswith("[dedup]") and "primeiro" in segunda


def test_gravar_faz_a_leitura_executar_de_novo(turno):
    gravar = ("write_file", {"path": "a.txt", "content": "segundo", "overwrite": True})
    turno(LER, gravar, LER)
    assert turno.reais == ["read_file", "write_file", "read_file"]
    assert "segundo" in _resultados(turno)[-1]


def test_acao_repetida_sempre_executa(turno):
    gravar = ("write_file", {"path": "b.txt", "content": "x", "overwrite": True})
    turno(gravar, gravar)
    assert turno.reais == ["write_file", "write_file"]


def test_ciclo_encerra_o_turno_com_o_motivo(turno):
    result = turno(*[LER] * 9)
    assert result["status"] == "completed"
    assert result["output"] == LOOP_STOPPED
    assert turno.reais == ["read_file"]
    assert len(turno.modelo.mensagens) == 5  # o modelo não é chamado de novo


def test_ciclo_encerra_as_demais_chamadas_do_lote(turno):
    gravar = ("write_file", {"path": "tarde.txt", "content": "x"})
    result = turno([*[LER] * 5, gravar])
    assert result["output"] == LOOP_STOPPED
    assert not (turno.pasta / "tarde.txt").exists()


def test_falha_repetida_avisa_o_modelo(turno):
    falha = ("read_file", {"path": "nao-existe.txt"})
    turno(falha, falha)
    primeira, segunda = _resultados(turno)
    assert "[WARN]" not in primeira
    assert "[WARN]" in segunda


def test_recusa_esperada_chega_ao_modelo_sem_rastro_na_tela(turno, capfd):
    result = turno(("read_file", {"path": "nao-existe.txt"}))
    assert result["status"] == "completed"
    assert "nao-existe.txt" in _resultados(turno)[0]
    saida = capfd.readouterr()
    assert "Traceback" not in saida.out + saida.err


def test_alternancia_sem_progresso_avisa(turno):
    listar = ("list_dir", {"path": "."})
    turno(LER, listar, LER, listar, LER, listar)
    assert "OSCILAÇÃO" in _resultados(turno)[-1]


# ─── O hook isolado: o que o roteiro acima não alcança ───


def _ctx(run_id="r"):
    return SimpleNamespace(run_id=run_id)


def test_falha_que_varia_os_argumentos_tambem_encerra():
    guard, tentativas = RepetitionGuard(), []

    def falha(**kwargs):
        tentativas.append(kwargs)
        raise ToolError("requer 'command'")

    for n in range(4):
        assert guard("run_command", falha, {"x": n}, _ctx()).is_error
    with pytest.raises(StopAgentRun):
        guard("run_command", falha, {"x": 4}, _ctx())
    assert len(tentativas) == 5
    assert guard.stop_reason("r") == LOOP_STOPPED


def test_mesma_falha_intercalada_e_bloqueada():
    guard = RepetitionGuard()

    def falha(**_):
        raise ToolError("não")

    for n in range(5):
        assert guard("run_command", falha, {"command": "x"}, _ctx()).is_error
        guard("read_file", lambda n=n, **_: f"r{n}", {"path": f"{n}"}, _ctx())
    assert guard("run_command", falha, {"command": "x"}, _ctx()).startswith("[BLOCKED]")


@pytest.mark.parametrize("tool", ["agno_github_create_issue", "send_message", "datetime_now", "browser_snapshot"])
def test_desconhecida_com_efeito_ou_volatil_nunca_vem_da_memoria(tool):
    guard, n = RepetitionGuard(), []
    for _ in range(3):
        assert "[dedup]" not in guard(tool, lambda **_: n.append(1) or f"ok {len(n)}", {}, _ctx())
    assert len(n) == 3


def test_um_run_nao_enxerga_as_chamadas_de_outro():
    guard = RepetitionGuard()
    guard("read_file", lambda **_: "antigo", {"path": "a"}, _ctx("r1"))
    assert guard("read_file", lambda **_: "novo", {"path": "a"}, _ctx("r2")) == "novo"


def test_cancelamento_passa_intacto_e_nao_conta_como_falha():
    guard = RepetitionGuard()

    def cancela(**_):
        raise RunCancelledException("parar")

    for _ in range(6):
        with pytest.raises(RunCancelledException):
            guard("run_command", cancela, {}, _ctx())
    assert guard.stop_reason("r") == ""


def test_execucao_assincrona_e_copia_do_agente():
    guard, n = RepetitionGuard(), []

    async def ler(**_):
        n.append(1)
        return "conteudo"

    async def duas():
        await guard("read_file", ler, {"path": "a"}, _ctx())
        repetida = copy.deepcopy(guard)("read_file", ler, {"path": "a"}, _ctx())
        assert repetida.startswith("[dedup]")

    asyncio.run(duas())
    assert n == [1]


# ─── Chamada de ferramenta escrita como texto ───


@pytest.mark.parametrize("texto", [
    'python\nfunction<｜tool▁sep｜>read_file\njson\n{"path": "a.txt"}\n',
    'Vou ler.\n<｜tool▁call▁begin｜>function<｜tool▁sep｜>read_file\n```json\n{"path": "a.txt"}\n```<｜tool▁call▁end｜>',
    '```json\n{"name": "read_file", "arguments": {"path": "a.txt"}}\n```',
    '{"id": "x", "function": {"name": "read_file"}, "arguments": {}}'.replace(
        '"read_file"}', '"read_file", "arguments": {"path": "a.txt"}}'),
])
def test_chamada_escrita_como_texto_e_executada(turno, texto):
    result = turno(texto)
    assert turno.reais == ["read_file"]
    assert result["final_text"] == "fim"
    assert "primeiro" in _resultados(turno)[0]


@pytest.mark.parametrize("texto", [
    'Use assim: {"name": "read_file", "arguments": {"path": "a.txt"}} e pronto.',
    'function<｜tool▁sep｜>apagar_tudo\njson\n{"path": "a.txt"}',
    'function<｜tool▁sep｜>read_file\njson\n{"path": ',
    "Resposta comum.",
])
def test_texto_que_nao_e_chamada_valida_nao_executa(texto):
    from bauer.core.runtime.agno_models import textual_tool_calls

    assert textual_tool_calls(texto, {"read_file"}) == []


@pytest.mark.parametrize("stream", [True, False])
def test_chamada_escrita_como_texto_vale_no_agentos(monkeypatch, stream):
    """O AgentOS usa os caminhos assíncronos do Agno, com e sem stream."""
    from agno.agent import Agent

    from bauer.core.runtime.adapters.agno_adapter import OfflineAgnoModel
    from bauer.core.runtime.agno_models import observe_model

    lidos, respostas = [], ['{"name": "ler", "arguments": {}}', "fim"]
    modelo = OfflineAgnoModel(id="x")

    async def ainvoke(self, *a, **k):
        return ModelResponse(role="assistant", content=respostas.pop(0))

    async def ainvoke_stream(self, *a, **k):
        yield ModelResponse(role="assistant", content=respostas.pop(0))

    monkeypatch.setattr(type(modelo), "ainvoke", ainvoke)
    monkeypatch.setattr(type(modelo), "ainvoke_stream", ainvoke_stream)

    def ler() -> str:
        """Lê."""
        lidos.append(1)
        return "ok"

    agente = Agent(model=observe_model(modelo), tools=[ler], telemetry=False)

    async def roda():
        if stream:
            async for _ in agente.arun("x", stream=True):
                pass
        else:
            await agente.arun("x")

    asyncio.run(roda())
    assert lidos == [1] and respostas == []


@pytest.mark.parametrize("stream", [True, False])
def test_provider_sobrecarregado_no_agentos_repete_so_a_chamada(monkeypatch, stream):
    from agno.agent import Agent
    from agno.exceptions import ModelProviderError

    from bauer.core.runtime.adapters.agno_adapter import OfflineAgnoModel
    from bauer.core.runtime.agno_models import observe_model

    monkeypatch.setattr("bauer.provider_retry.retry_delay_s", lambda n: 0.0)
    respostas = [ModelProviderError("caiu", status_code=503), "fim"]
    falhas = []
    modelo = OfflineAgnoModel(id="x")

    def proxima():
        item = respostas.pop(0)
        if isinstance(item, Exception):
            raise item
        return ModelResponse(role="assistant", content=item)

    async def ainvoke(self, *a, **k):
        return proxima()

    async def ainvoke_stream(self, *a, **k):
        yield proxima()

    monkeypatch.setattr(type(modelo), "ainvoke", ainvoke)
    monkeypatch.setattr(type(modelo), "ainvoke_stream", ainvoke_stream)
    agente = Agent(model=observe_model(modelo, lambda: falhas.append(1)), telemetry=False)

    async def roda():
        if stream:
            async for _ in agente.arun("x", stream=True):
                pass
        else:
            await agente.arun("x")

    asyncio.run(roda())
    assert respostas == [] and falhas == [1]


def test_falha_depois_de_texto_mostrado_nao_repete(monkeypatch):
    from agno.exceptions import ModelProviderError

    from bauer.core.runtime.agno_models import observe_model

    chamadas = []

    class Modelo:
        def process_response_stream(self):
            chamadas.append(1)
            yield ModelResponse(content="metade")
            raise ModelProviderError("caiu", status_code=503)

    monkeypatch.setattr("bauer.provider_retry.retry_delay_s", lambda n: 0.0)
    with pytest.raises(ModelProviderError):
        list(observe_model(Modelo()).process_response_stream())
    assert chamadas == [1]


# ── Times (sprint 95) ────────────────────────────────────────────────────────

def _time(tmp_path, monkeypatch, lider, membro):
    """Time de verdade; cada modelo segue a função do seu papel."""
    from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter, OfflineAgnoModel

    def constroi(self, spec):
        fn = lider if spec["model"] == "lider" else membro
        modelo = OfflineAgnoModel(id=spec["model"])

        async def ainvoke_stream(self, *a, **k):
            yield fn(k["messages"])

        monkeypatch.setattr(type(modelo), "invoke", lambda self, *a, **k: fn(k["messages"]))
        monkeypatch.setattr(type(modelo), "invoke_stream", lambda self, *a, **k: iter([fn(k["messages"])]))
        monkeypatch.setattr(type(modelo), "ainvoke_stream", ainvoke_stream)
        return modelo

    monkeypatch.setattr(AgnoRuntimeAdapter, "_build_model", constroi)
    monkeypatch.setattr("bauer.provider_retry.retry_delay_s", lambda n: 0.0)
    adapter = AgnoRuntimeAdapter(adapter_config={"db_file": str(tmp_path / "time.db")})
    spec = {"id": "t", "supervisor": {"provider": "openai", "model": "lider"},
            "members": [{"id": "m1", "name": "m1", "provider": "openrouter", "model": "membro"}]}
    return adapter, spec


def _delega(n, tarefa="some 2+2", custo=None):
    import json

    from agno.metrics import MessageMetrics

    return ModelResponse(
        role="assistant",
        response_usage=MessageMetrics(input_tokens=10, output_tokens=1, total_tokens=11, cost=custo),
        tool_calls=[{"id": f"c{n}", "type": "function", "function": {
            "name": "delegate_task_to_member",
            "arguments": json.dumps({"member_id": "m1", "task": tarefa})}}])


@pytest.mark.parametrize("assincrono", [False, True])
def test_lider_que_repete_a_mesma_delegacao_e_avisado_e_parado(tmp_path, monkeypatch, assincrono):
    vistas, membro = [], []

    def lider(mensagens):
        vistas.append(str(mensagens[-1].content))
        return _delega(len(vistas)) if len(vistas) < 12 else ModelResponse(role="assistant", content="fim")

    def responde(mensagens):
        membro.append(1)
        return ModelResponse(role="assistant", content="4")

    adapter, spec = _time(tmp_path, monkeypatch, lider, responde)
    time = adapter._build_team(adapter._normalize_team_spec(spec))

    async def roda():
        return [e async for e in time.arun("x", stream=True, stream_events=True, run_id="r")]

    eventos = asyncio.run(roda()) if assincrono else list(
        time.run("x", stream=True, stream_events=True, run_id="r"))
    assert len(membro) == 4  # a quinta delegação não chega ao membro
    assert "3 vezes seguidas" in vistas[3] and "vezes seguidas" not in vistas[2]
    assert "Loop detectado" in str(eventos[-1].content)


def test_time_parado_devolve_o_motivo(tmp_path, monkeypatch):
    adapter, spec = _time(tmp_path, monkeypatch, lambda m: _delega(len(m)),
                          lambda m: ModelResponse(role="assistant", content="4"))
    resultado = adapter.run_team({"run_id": "r", "task": "x", "team_spec": spec,
                                  "agent_specs": spec["members"], "supervisor_spec": spec["supervisor"]})
    assert resultado.get("error") is None
    assert "Loop detectado" in resultado["output"]


def test_erro_de_ferramenta_do_lider_nao_derruba_o_time(tmp_path, monkeypatch):
    from bauer.core.runtime.agno_repetition import RepetitionGuard as Guarda

    vistas, original = [], Guarda.__call__

    def quebra_a_primeira(self, function_name, function, arguments, run_context=None):
        if len(vistas) == 1:
            raise RuntimeError("ferramenta quebrou")
        return original(self, function_name, function, arguments, run_context)

    def lider(mensagens):
        vistas.append(str(mensagens[-1].content))
        n = len(vistas)
        return _delega(n) if n < 3 else ModelResponse(role="assistant", content="fim")

    monkeypatch.setattr(Guarda, "__call__", quebra_a_primeira)
    adapter, spec = _time(tmp_path, monkeypatch, lider, lambda m: ModelResponse(role="assistant", content="4"))
    resultado = adapter.run_team({"run_id": "r", "task": "x", "team_spec": spec,
                                  "agent_specs": spec["members"], "supervisor_spec": spec["supervisor"]})
    assert "ferramenta quebrou" in vistas[1]
    assert resultado["status"] == "completed" and resultado["output"].endswith("fim")


def test_lider_que_muda_a_tarefa_nao_e_parado(tmp_path, monkeypatch):
    vistas = []

    def lider(mensagens):
        vistas.append(1)
        n = len(vistas)
        return _delega(n, f"parte {n}") if n < 8 else ModelResponse(role="assistant", content="fim")

    adapter, spec = _time(tmp_path, monkeypatch, lider,
                          lambda m: ModelResponse(role="assistant", content="ok"))
    resultado = adapter.run_team({"run_id": "r", "task": "x", "team_spec": spec,
                                  "agent_specs": spec["members"], "supervisor_spec": spec["supervisor"]})
    assert len(vistas) == 8 and resultado["output"].strip().endswith("fim")


@pytest.mark.parametrize("falha", [False, True])
def test_custo_do_time_soma_cada_chamada_com_o_modelo_certo(tmp_path, monkeypatch, falha):
    from agno.exceptions import ModelProviderError
    from agno.metrics import MessageMetrics

    from bauer.cost_meter import cost_sink

    vistas = []

    def lider(mensagens):
        vistas.append(1)
        if len(vistas) == 1:
            return _delega(1, custo=0.5)
        if falha:
            raise ModelProviderError("chave recusada", status_code=401)
        return ModelResponse(role="assistant", content="fim", response_usage=MessageMetrics(input_tokens=1, cost=0.25))

    def membro(mensagens):
        return ModelResponse(role="assistant", content="4", response_usage=MessageMetrics(input_tokens=1, cost=2.0))

    adapter, spec = _time(tmp_path, monkeypatch, lider, membro)
    custos = []
    token = cost_sink.set(lambda provider, model, usage, custo: custos.append((provider, model, custo if usage else None)))
    try:
        resultado = adapter.run_team({"run_id": "r", "task": "x", "team_spec": spec,
                                      "agent_specs": spec["members"], "supervisor_spec": spec["supervisor"]})
    finally:
        cost_sink.reset(token)
    assert resultado["status"] == ("failed" if falha else "completed")
    assert custos == [("openai", "lider", 0.5), ("openrouter", "membro", 2.0),
                      ("openai", "lider", None if falha else 0.25)]


def test_agentos_le_o_motivo_da_parada():
    from types import SimpleNamespace

    from bauer.core.runtime.agno_repetition import LOOP_STOPPED

    guard = RepetitionGuard()
    guard._state("r").stopped = LOOP_STOPPED
    vazio, parcial, normal = (SimpleNamespace(run_id=r, content=c)
                              for r, c in (("r", None), ("r", "metade"), ("outro", "ok")))
    for saida in (vazio, parcial, normal):
        guard.explain_stop(saida)
    assert (vazio.content, parcial.content, normal.content) == (
        LOOP_STOPPED, f"metade\n\n{LOOP_STOPPED}", "ok")


def test_ciclo_de_gravar_e_ler_para_antes_do_teto(turno):
    """Grava igual, lê igual, grava de novo: nunca há duas iguais em seguida."""
    ciclo = [("write_file", {"path": "b.txt", "content": "x", "overwrite": True}), ("read_file", {"path": "b.txt"}), ("list_dir", {"path": "."})]
    resultado = turno(*(ciclo * 20))
    assert len(turno.reais) <= 20
    assert LOOP_STOPPED in json.dumps(resultado, default=str, ensure_ascii=False)


def test_edicoes_diferentes_nao_sao_ciclo(turno):
    passos = [p for n in range(15) for p in (("write_file", {"path": "b.txt", "content": str(n), "overwrite": True}), ("list_dir", {"path": "."}))]
    turno(*passos)
    assert turno.reais.count("write_file") == 15


def test_tempo_de_execucao_nao_conta_como_novidade():
    from bauer.core.runtime.agno_repetition import _RunState

    state = _RunState(None, "r")
    counts = [state.count_stale("run_command", {"command": "pytest"}, f"2 failed in 0.{n}s às 10:0{n}") for n in range(4)]
    assert counts == [0, 1, 2, 3]
    assert state.count_stale("run_command", {"command": "pytest"}, "1 failed in 0.1s") == 0
    assert state.count_stale("run_command", {"command": "pytest"}, "progresso 40%") == 0
    assert state.count_stale("run_command", {"command": "pytest"}, "progresso 41%") == 0
