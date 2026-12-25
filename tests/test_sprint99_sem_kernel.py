"""Chamadores sem o Kernel e herdados da fase 4 do plano 069 (sprint 99)."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from bauer.core.runtime.resilience import RuntimeControl
from bauer.core.runtime.run_manager import RunManager

RAIZ = Path(__file__).resolve().parent.parent


def _modulos(arquivo: Path) -> set[str]:
    """Módulos importados, com os relativos resolvidos."""
    pacote = list(arquivo.relative_to(RAIZ).with_suffix("").parts[:-1])
    achados = set()
    for no in ast.walk(ast.parse(arquivo.read_text(encoding="utf-8"))):
        if isinstance(no, ast.Import):
            achados |= {a.name for a in no.names}
        elif isinstance(no, ast.ImportFrom):
            base = pacote[:len(pacote) - no.level + 1] if no.level else []
            modulo = ".".join([*base, *([no.module] if no.module else [])])
            achados |= {modulo, *(f"{modulo}.{a.name}" for a in no.names)}
    return achados


def test_ninguem_fora_do_kernel_importa_o_kernel():
    culpados = [
        str(p.relative_to(RAIZ)) for pasta in ("bauer", "evals", "deploy") for p in (RAIZ / pasta).rglob("*.py")
        if not p.is_relative_to(RAIZ / "bauer" / "core" / "kernel")
        and any(m == "bauer.core.kernel" or m.startswith("bauer.core.kernel.") for m in _modulos(p))]
    assert culpados == []


def test_kill_switch_alcanca_agente_do_agentos(tmp_path, monkeypatch):
    import agno.os
    from agno.exceptions import InputCheckError

    from bauer.agentos_app import build_agentos_app

    config = tmp_path / "config.yaml"
    config.write_text("model:\n  provider: ollama\n  name: llama3\n", encoding="utf-8")
    raiz = tmp_path / "runtime"
    montado = {}
    original = agno.os.AgentOS

    def captura(*args, **kwargs):
        montado.update(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(agno.os, "AgentOS", captura)
    build_agentos_app(config_path=config, workspace=tmp_path, runtime_root=raiz)
    agentes = montado["agents"]
    RuntimeControl(root=raiz).set_kill_switch(True)
    assert agentes
    for agente in agentes:
        with pytest.raises(InputCheckError):
            agente.pre_hooks[0]()


def test_equipe_agendador_e_cli_informam_o_estado_do_bauer(tmp_path, monkeypatch):
    from bauer.commands import kernel_cmd
    from bauer.core.runtime.adapters import agno_adapter
    from bauer.core.runtime.agno_team_orchestrator import AgnoTeamOrchestrator
    from bauer.core.runtime.scheduler import Scheduler

    assert AgnoTeamOrchestrator(kernel=None, root=tmp_path)._adapter().runtime_policy_root == tmp_path
    assert Scheduler(root=tmp_path).adapter_factory("agno").runtime_policy_root == tmp_path

    raizes = []
    monkeypatch.setattr(agno_adapter.AgnoRuntimeAdapter, "run_agent",
                        lambda self, _req: raizes.append(self.runtime_policy_root) or {"output": "ok"})
    cfg = SimpleNamespace(model=SimpleNamespace(provider="ollama", name="m"))
    kernel_cmd._executor(cfg, tmp_path)({"task": "x"})
    assert raizes == [tmp_path]


@pytest.mark.parametrize("desfecho", ["cancelled", "failed"])
def test_encerrar_o_run_por_fora_para_a_equipe(tmp_path, monkeypatch, desfecho):
    from agno.run.cancel import raise_if_cancelled

    from bauer.agno_runtime import cancellation
    from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter

    monkeypatch.setattr(cancellation, "INTERVALO_S", 0.0)
    runs = RunManager(root=tmp_path)
    run = runs.create_run(session_id="s", status="running")
    passos = []

    class Equipe:
        def run(self, _prompt, *, run_id, **_kw):
            cancellation.manager().register_run(run_id)
            for passo in range(3):
                raise_if_cancelled(run_id)
                passos.append(passo)
                RunManager(root=tmp_path).update_run(run_id, status=desfecho)
                yield SimpleNamespace(event="TeamRunContent", content="x", run_id=run_id)

    adapter = AgnoRuntimeAdapter(runtime_policy_root=tmp_path)
    monkeypatch.setattr(adapter, "_legacy_team_for_request", lambda *a, **k: Equipe())
    list(adapter.stream_team({"run_id": run.id, "task": "x"}))
    assert passos == [0]


def test_benchmark_para_no_teto_de_custo(tmp_path, monkeypatch):
    from bauer.commands import benchmark_cmd
    from bauer.config_loader import BauerConfig
    from bauer.cost_meter import cost_sink
    from bauer.execution_control import checkpoint_execution

    config = BauerConfig.model_validate({
        "model": {"provider": "ollama", "name": "m"}, "loop": {"max_cost_usd": 0.05}})
    monkeypatch.setattr("bauer.commands._runtime._load_or_die", lambda *_a: (config, None))
    chamadas = []

    def turno(*_a, **_k):
        for _ in range(5):
            checkpoint_execution()
            chamadas.append(1)
            cost_sink.get()("openrouter", "m", {"total_tokens": 1}, 0.04)
        return "nunca", []

    monkeypatch.setattr("bauer.core.runtime.agno_turn.run_agno_turn", turno)
    estado = tmp_path / "rt"
    executa = benchmark_cmd._build_executor(estado, Path("config.yaml"), Path("models.yaml"))
    run_id = executa(SimpleNamespace(id="c", prompt="faça"), tmp_path)
    run = RunManager(root=estado).get_run(run_id)
    assert (len(chamadas), run.status) == (2, "failed")
    assert cost_sink.get() is None


def test_barra_do_cli_mostra_a_validacao():
    from bauer.ui_hud import estado_do_evento

    assert estado_do_evento("run.validation.started", "running") == "evaluating"


def test_estado_deixado_pelo_kernel_continua_utilizavel(tmp_path):
    """Atualizar com uma aprovação pendente e um run preso não perde nenhum dos dois."""
    from bauer.agno_runtime import Governance
    from bauer.core.kernel import BauerKernel, KernelRequest
    from bauer.core.policy.approvals import ApprovalManager
    from bauer.core.policy.engine import PolicyEngine

    regra = [{"id": "r", "operation": "runtime.execute", "action": "ask", "reason": "confirme"}]

    def monta(classe):
        runs = RunManager(root=tmp_path)
        return classe(runs=runs, bus=runs.event_bus, approvals=ApprovalManager(root=tmp_path, event_bus=runs.event_bus),
                      policy=PolicyEngine(workspace=tmp_path, runtime_root=tmp_path, rules=regra),
                      heartbeat_interval_s=0)

    antigo = monta(BauerKernel)
    pendente = antigo.execute(KernelRequest(task="publicar"), executor=lambda _p: {"output": "cedo demais"})
    preso = antigo.runs.create_run(session_id="s", status="evaluating")
    assert pendente.status == "waiting_approval"

    novo = monta(Governance)
    pronto = novo.approve(pendente.approval_id, executor=lambda p: {"output": f"feito: {p['task']}"})
    assert (pronto.status, pronto.run_id, pronto.output) == ("completed", pendente.run_id, "feito: publicar")
    assert [r["run_id"] for r in novo.recover(max_age_s=0)] == [preso.id]
    assert novo.runs.get_run(preso.id).status == "failed"


def test_time_que_acompanha_o_bauer_monta_pela_cli_e_pelo_painel(tmp_path):
    from bauer.config_loader import BauerConfig
    from bauer.core.runtime.agno_team_orchestrator import AgnoTeamOrchestrator

    config = BauerConfig.model_validate({
        "model": {"provider": "ollama", "name": "m"}, "agent": {"workspace": str(tmp_path)}})
    orquestra = AgnoTeamOrchestrator(kernel=None, config=config, root=tmp_path / "rt")
    pedido = orquestra._adapter_request(
        orquestra._require_team("bauer.software_team"), {"task": "x"}, user_id="u")
    time = orquestra._adapter()._legacy_team_for_request(pedido, session_id="s", user_id="u")
    assert len(time.members) >= 8


def test_adaptador_devolve_o_custo_medido_sem_tirar_o_de_quem_mede_fora():
    from bauer.core.runtime.adapters.agno_adapter import _com_uso
    from bauer.cost_meter import cost_sink

    fora = []
    token = cost_sink.set(lambda *a: fora.append(a[3]))
    try:
        def executa(_req):
            for custo in (0.01, 0.02):
                cost_sink.get()("openrouter", "m", {"total_tokens": 9}, custo)
            return {"status": "failed", "error": "x", "metadata": {"tools": [{"tool_name": "read_file"}]}}

        r = _com_uso(executa, {})
        assert cost_sink.get() is not None and len(fora) == 2
    finally:
        cost_sink.reset(token)
    assert (round(r["cost_usd"], 4), r["llm_calls_count"], r["tool_calls_count"], r["usage_known"]) == (0.03, 2, 1, True)
    assert r["status"] == "failed"


def test_aprovacao_remota_aceita_o_kill_switch_e_recusa_hook_estranho(tmp_path):
    from agno.agent import Agent

    from bauer.agentos_approval_coordinator import RemoteApprovalCoordinator
    from bauer.agentos_approval_store import ApprovalConflict
    from bauer.agno_runtime.hooks import fail_closed, pre_hooks

    valida = RemoteApprovalCoordinator._validate_implicit_sources
    valida(Agent(pre_hooks=pre_hooks(tmp_path)))
    for estranho in (lambda: None, fail_closed(lambda: None)):
        with pytest.raises(ApprovalConflict):
            valida(Agent(pre_hooks=[*pre_hooks(tmp_path), estranho]))
