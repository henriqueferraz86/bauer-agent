"""Governança do ``agno_runtime``: mesma entrada, mesmo desfecho que o Kernel (plano 069, fase 4)."""

from __future__ import annotations

import re
import threading
from pathlib import Path

import pytest
from agno.agent import Agent
from agno.exceptions import InputCheckError, OutputCheckError

from bauer.agno_runtime import Governance, GovernanceStateError, RunRequest, continue_governed, run_governed
from bauer.agno_runtime.evaluator import CallableGate, Evaluator
from bauer.agno_runtime.hooks import KILL_SWITCH, fail_closed, pre_hooks
from bauer.core.policy.approvals import ApprovalManager
from bauer.core.policy.engine import PolicyEngine
from bauer.core.runtime.autonomy import BudgetManager
from bauer.core.runtime.resilience import RuntimeControl
from bauer.core.runtime.run_manager import RunManager
from bauer.core.task import TaskContract

RAIZ = Path(__file__).resolve().parent.parent / "bauer"


def _regra(acao):
    return [{"id": "r", "operation": "runtime.execute", "action": acao, "reason": f"regra {acao}"}]


class _Kit:
    """Os componentes reais, com a Governance por cima."""

    def __init__(self, classe, root, *, rules=None, gates=None, max_replans=0, orcamento=100.0, contract=None):
        root.mkdir(parents=True, exist_ok=True)
        self.runs = RunManager(root=root)
        self.budget = BudgetManager(store=self.runs.store)
        self.budget.set_profile(daily_budget_usd=orcamento, max_parallel_runs=10)
        self.control = RuntimeControl(store=self.runs.store)
        self.approvals = ApprovalManager(root=root, event_bus=self.runs.event_bus)
        self.gov = classe(
            runs=self.runs, control=self.control, budget=self.budget, approvals=self.approvals,
            policy=PolicyEngine(workspace=root, runtime_root=root, rules=rules or []),
            evaluator=Evaluator(gates, max_replans=max_replans) if gates is not None else None,
            contract=contract, heartbeat_interval_s=0)
        self.chamadas: list[dict] = []

    def executor(self, *respostas):
        fila = list(respostas) or [{"output": "feito", "cost_estimate": 0.25, "tool_calls_count": 2}]

        def roda(payload):
            self.chamadas.append(payload)
            resposta = fila.pop(0) if len(fila) > 1 else fila[0]
            if isinstance(resposta, BaseException):
                raise resposta
            return dict(resposta)
        return roda

    def retrato(self, gov):
        run = self.runs.get_run(gov.run_id)
        tipos = {e.event_type for e in self.runs.event_bus.list_events(run_id=run.id)}
        return {
            "status": gov.status, "erro": gov.error, "saida": gov.output, "barrado": gov.blocked_before_start,
            "chamadas": len(self.chamadas), "run": run.status, "custo": run.cost_estimate,
            "tools": run.tool_calls_count, "validado": run.validation_passed,
            "aprovacoes": sorted(a.status for a in self.approvals.list()),
            # Estados intermediários do Kernel não têm equivalente, de propósito. E ele
            # publicava ``run.started`` antes de descobrir que o run estava barrado.
            "eventos": sorted(tipos - {"run.state.changed", "run.planning.started"}
                              - (set() if self.chamadas else {"run.started"})),
        }


def _kill_switch(k):
    k.control.set_kill_switch(True)
    return run_governed(k.gov, k.executor(), agent_id="a", task="x")


def _simples(k):
    return run_governed(k.gov, k.executor(), agent_id="a", task="x")


def _com(*respostas, **extra):
    return lambda k: run_governed(k.gov, k.executor(*respostas), agent_id="a", task="x", **extra)


def _kill_switch_depois_de_admitir(k):
    run, _ = k.gov.admit(RunRequest(task="x"))
    k.control.set_kill_switch(True)
    return continue_governed(k.gov, run.id, k.executor())


def _cancelado_na_fila(k):
    run, _ = k.gov.admit(RunRequest(task="x"))
    original = k.gov.policy.evaluate

    def cancela(*a, **kw):
        k.runs.cancel_run(run.id)
        return original(*a, **kw)
    k.gov.policy.evaluate = cancela
    return continue_governed(k.gov, run.id, k.executor())


def _aprovado(k):
    pedido = run_governed(k.gov, k.executor(), agent_id="a", task="x")
    assert pedido.status == "blocked" and k.chamadas == []
    k.gov.approve(pedido.approval_id)
    return continue_governed(k.gov, pedido.run_id, k.executor())


def _negado(k):
    pedido = run_governed(k.gov, k.executor(), agent_id="a", task="x")
    k.gov.deny(pedido.approval_id)
    return pedido


def _gate(aprova_na):
    vezes = [0]

    def confere(_request, _resultado):
        vezes[0] += 1
        return True if vezes[0] >= aprova_na else "faltou o teste"
    return CallableGate("aceite", confere)


CENARIOS = {
    "conclui": (_simples, {}),
    "kill_switch": (_kill_switch, {}),
    "kill_switch_na_continuacao": (_kill_switch_depois_de_admitir, {}),
    "policy_negada": (_simples, {"rules": _regra("deny")}),
    "policy_pede_aprovacao": (_simples, {"rules": _regra("ask")}),
    "aprovado_e_continuado": (_aprovado, {"rules": _regra("ask")}),
    "aprovacao_negada": (_negado, {"rules": _regra("ask")}),
    "contrato_exige_aprovacao": (_simples, {"contract": TaskContract(id="t", objective="x", requires_approval=True)}),
    "orcamento_estourado": (_simples, {"orcamento": 0.0}),
    "gate_reprova": (_simples, {"gates": lambda: [_gate(9)]}),
    "gate_reprova_e_corrige": (_com({"output": "a"}, {"output": "b"}), {"gates": lambda: [_gate(2)], "max_replans": 1}),
    "replan_esteril": (_com({"output": "a"}), {"gates": lambda: [_gate(9)], "max_replans": 5}),
    "executor_lanca": (_com(RuntimeError("provider caiu")), {}),
    "executor_falha_com_custo": (_com({"status": "failed", "error": "e", "cost_estimate": 0.1}), {}),
    "executor_cancela": (_com({"status": "cancelled", "error": "parou"}), {}),
    "ctrl_c": (_com(KeyboardInterrupt()), {}),
    "retry": (_com({"status": "failed", "error": "e", "cost_estimate": 0.1}, {"output": "ok", "cost_estimate": 0.2},
                   max_retries=1), {}),
}


#: O que o Kernel devolvia em cada cenário, gravado antes de ele sair (sprint 101).
DESFECHOS = {'aprovacao_negada': [{'status': 'blocked',
                       'erro': None,
                       'saida': None,
                       'barrado': True,
                       'chamadas': 0,
                       'run': 'failed',
                       'custo': None,
                       'tools': 0,
                       'validado': None,
                       'aprovacoes': ['denied'],
                       'eventos': ['approval.denied', 'approval.requested', 'policy.evaluated', 'run.created',
                                   'run.failed']},
                      {'daily': {'limit_usd': 100.0, 'used_usd': 0.0, 'remaining_usd': 100.0, 'exceeded': False},
                       'weekly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                       'monthly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                       'by_agent': {},
                       'by_company': {}}],
 'aprovado_e_continuado': [{'status': 'completed',
                            'erro': None,
                            'saida': 'feito',
                            'barrado': False,
                            'chamadas': 1,
                            'run': 'completed',
                            'custo': 0.25,
                            'tools': 2,
                            'validado': None,
                            'aprovacoes': ['approved'],
                            'eventos': ['approval.accepted', 'approval.requested', 'policy.evaluated',
                                        'run.completed', 'run.created', 'run.started']},
                           {'daily': {'limit_usd': 100.0,
                                      'used_usd': 0.25,
                                      'remaining_usd': 99.75,
                                      'exceeded': False},
                            'weekly': {'limit_usd': None, 'used_usd': 0.25, 'remaining_usd': None, 'exceeded': False},
                            'monthly': {'limit_usd': None,
                                        'used_usd': 0.25,
                                        'remaining_usd': None,
                                        'exceeded': False},
                            'by_agent': {},
                            'by_company': {}}],
 'conclui': [{'status': 'completed',
              'erro': None,
              'saida': 'feito',
              'barrado': False,
              'chamadas': 1,
              'run': 'completed',
              'custo': 0.25,
              'tools': 2,
              'validado': None,
              'aprovacoes': [],
              'eventos': ['policy.evaluated', 'run.completed', 'run.created', 'run.started']},
             {'daily': {'limit_usd': 100.0, 'used_usd': 0.25, 'remaining_usd': 99.75, 'exceeded': False},
              'weekly': {'limit_usd': None, 'used_usd': 0.25, 'remaining_usd': None, 'exceeded': False},
              'monthly': {'limit_usd': None, 'used_usd': 0.25, 'remaining_usd': None, 'exceeded': False},
              'by_agent': {},
              'by_company': {}}],
 'contrato_exige_aprovacao': [{'status': 'blocked',
                               'erro': None,
                               'saida': None,
                               'barrado': True,
                               'chamadas': 0,
                               'run': 'waiting_approval',
                               'custo': None,
                               'tools': 0,
                               'validado': None,
                               'aprovacoes': ['pending'],
                               'eventos': ['approval.requested', 'policy.evaluated', 'run.created']},
                              {'daily': {'limit_usd': 100.0,
                                         'used_usd': 0.0,
                                         'remaining_usd': 100.0,
                                         'exceeded': False},
                               'weekly': {'limit_usd': None,
                                          'used_usd': 0.0,
                                          'remaining_usd': None,
                                          'exceeded': False},
                               'monthly': {'limit_usd': None,
                                           'used_usd': 0.0,
                                           'remaining_usd': None,
                                           'exceeded': False},
                               'by_agent': {},
                               'by_company': {}}],
 'ctrl_c': [{'status': 'cancelled',
             'erro': 'interrompido pelo usuário (Ctrl+C)',
             'saida': None,
             'barrado': False,
             'chamadas': 1,
             'run': 'cancelled',
             'custo': None,
             'tools': 0,
             'validado': None,
             'aprovacoes': [],
             'eventos': ['policy.evaluated', 'run.cancelled', 'run.created', 'run.started']},
            {'daily': {'limit_usd': 100.0, 'used_usd': 0.0, 'remaining_usd': 100.0, 'exceeded': False},
             'weekly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
             'monthly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
             'by_agent': {},
             'by_company': {}}],
 'executor_cancela': [{'status': 'cancelled',
                       'erro': 'parou',
                       'saida': None,
                       'barrado': False,
                       'chamadas': 1,
                       'run': 'cancelled',
                       'custo': None,
                       'tools': 0,
                       'validado': None,
                       'aprovacoes': [],
                       'eventos': ['policy.evaluated', 'run.cancelled', 'run.created', 'run.started']},
                      {'daily': {'limit_usd': 100.0, 'used_usd': 0.0, 'remaining_usd': 100.0, 'exceeded': False},
                       'weekly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                       'monthly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                       'by_agent': {},
                       'by_company': {}}],
 'executor_falha_com_custo': [{'status': 'failed',
                               'erro': 'e',
                               'saida': None,
                               'barrado': False,
                               'chamadas': 1,
                               'run': 'failed',
                               'custo': 0.1,
                               'tools': 0,
                               'validado': None,
                               'aprovacoes': [],
                               'eventos': ['policy.evaluated', 'run.created', 'run.failed', 'run.started']},
                              {'daily': {'limit_usd': 100.0,
                                         'used_usd': 0.1,
                                         'remaining_usd': 99.9,
                                         'exceeded': False},
                               'weekly': {'limit_usd': None,
                                          'used_usd': 0.1,
                                          'remaining_usd': None,
                                          'exceeded': False},
                               'monthly': {'limit_usd': None,
                                           'used_usd': 0.1,
                                           'remaining_usd': None,
                                           'exceeded': False},
                               'by_agent': {},
                               'by_company': {}}],
 'executor_lanca': [{'status': 'failed',
                     'erro': 'provider caiu',
                     'saida': None,
                     'barrado': False,
                     'chamadas': 1,
                     'run': 'failed',
                     'custo': None,
                     'tools': 0,
                     'validado': None,
                     'aprovacoes': [],
                     'eventos': ['policy.evaluated', 'run.created', 'run.failed', 'run.started']},
                    {'daily': {'limit_usd': 100.0, 'used_usd': 0.0, 'remaining_usd': 100.0, 'exceeded': False},
                     'weekly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                     'monthly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                     'by_agent': {},
                     'by_company': {}}],
 'gate_reprova': [{'status': 'failed',
                   'erro': 'quality gate: aceite: faltou o teste',
                   'saida': 'feito',
                   'barrado': False,
                   'chamadas': 1,
                   'run': 'failed',
                   'custo': 0.25,
                   'tools': 2,
                   'validado': False,
                   'aprovacoes': [],
                   'eventos': ['policy.evaluated', 'run.created', 'run.failed', 'run.started',
                               'run.validation.failed', 'run.validation.started']},
                  {'daily': {'limit_usd': 100.0, 'used_usd': 0.25, 'remaining_usd': 99.75, 'exceeded': False},
                   'weekly': {'limit_usd': None, 'used_usd': 0.25, 'remaining_usd': None, 'exceeded': False},
                   'monthly': {'limit_usd': None, 'used_usd': 0.25, 'remaining_usd': None, 'exceeded': False},
                   'by_agent': {},
                   'by_company': {}}],
 'gate_reprova_e_corrige': [{'status': 'completed',
                             'erro': None,
                             'saida': 'b',
                             'barrado': False,
                             'chamadas': 2,
                             'run': 'completed',
                             'custo': None,
                             'tools': 0,
                             'validado': True,
                             'aprovacoes': [],
                             'eventos': ['policy.evaluated', 'run.completed', 'run.created', 'run.replanning',
                                         'run.started', 'run.validation.failed', 'run.validation.started']},
                            {'daily': {'limit_usd': 100.0,
                                       'used_usd': 0.0,
                                       'remaining_usd': 100.0,
                                       'exceeded': False},
                             'weekly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                             'monthly': {'limit_usd': None,
                                         'used_usd': 0.0,
                                         'remaining_usd': None,
                                         'exceeded': False},
                             'by_agent': {},
                             'by_company': {}}],
 'kill_switch': [{'status': 'blocked',
                  'erro': 'runtime kill switch ativo',
                  'saida': None,
                  'barrado': True,
                  'chamadas': 0,
                  'run': 'cancelled',
                  'custo': None,
                  'tools': 0,
                  'validado': None,
                  'aprovacoes': [],
                  'eventos': ['run.cancelled', 'run.created']},
                 {'daily': {'limit_usd': 100.0, 'used_usd': 0.0, 'remaining_usd': 100.0, 'exceeded': False},
                  'weekly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                  'monthly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                  'by_agent': {},
                  'by_company': {}}],
 'kill_switch_na_continuacao': [{'status': 'cancelled',
                                 'erro': 'runtime kill switch ativo',
                                 'saida': None,
                                 'barrado': True,
                                 'chamadas': 0,
                                 'run': 'cancelled',
                                 'custo': None,
                                 'tools': 0,
                                 'validado': None,
                                 'aprovacoes': [],
                                 'eventos': ['policy.evaluated', 'run.cancelled', 'run.created']},
                                {'daily': {'limit_usd': 100.0,
                                           'used_usd': 0.0,
                                           'remaining_usd': 100.0,
                                           'exceeded': False},
                                 'weekly': {'limit_usd': None,
                                            'used_usd': 0.0,
                                            'remaining_usd': None,
                                            'exceeded': False},
                                 'monthly': {'limit_usd': None,
                                             'used_usd': 0.0,
                                             'remaining_usd': None,
                                             'exceeded': False},
                                 'by_agent': {},
                                 'by_company': {}}],
 'orcamento_estourado': [{'status': 'blocked',
                          'erro': 'policy deny: budget exceeded for daily: used=$0.0000 limit=$0.0000',
                          'saida': None,
                          'barrado': True,
                          'chamadas': 0,
                          'run': 'failed',
                          'custo': None,
                          'tools': 0,
                          'validado': None,
                          'aprovacoes': [],
                          'eventos': ['budget.exceeded', 'policy.evaluated', 'run.created', 'run.failed']},
                         {'daily': {'limit_usd': 0.0, 'used_usd': 0.0, 'remaining_usd': 0.0, 'exceeded': True},
                          'weekly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                          'monthly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                          'by_agent': {},
                          'by_company': {}}],
 'policy_negada': [{'status': 'blocked',
                    'erro': 'policy deny: regra deny',
                    'saida': None,
                    'barrado': True,
                    'chamadas': 0,
                    'run': 'failed',
                    'custo': None,
                    'tools': 0,
                    'validado': None,
                    'aprovacoes': [],
                    'eventos': ['policy.evaluated', 'run.created', 'run.failed']},
                   {'daily': {'limit_usd': 100.0, 'used_usd': 0.0, 'remaining_usd': 100.0, 'exceeded': False},
                    'weekly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                    'monthly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                    'by_agent': {},
                    'by_company': {}}],
 'policy_pede_aprovacao': [{'status': 'blocked',
                            'erro': None,
                            'saida': None,
                            'barrado': True,
                            'chamadas': 0,
                            'run': 'waiting_approval',
                            'custo': None,
                            'tools': 0,
                            'validado': None,
                            'aprovacoes': ['pending'],
                            'eventos': ['approval.requested', 'policy.evaluated', 'run.created']},
                           {'daily': {'limit_usd': 100.0, 'used_usd': 0.0, 'remaining_usd': 100.0, 'exceeded': False},
                            'weekly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                            'monthly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                            'by_agent': {},
                            'by_company': {}}],
 'replan_esteril': [{'status': 'failed',
                     'erro': 'quality gate: aceite: faltou o teste (replan 1 devolveu a mesma saída — o feedback não '
                             'foi incorporado)',
                     'saida': 'a',
                     'barrado': False,
                     'chamadas': 2,
                     'run': 'failed',
                     'custo': None,
                     'tools': 0,
                     'validado': False,
                     'aprovacoes': [],
                     'eventos': ['policy.evaluated', 'run.created', 'run.failed', 'run.progress.warning',
                                 'run.replanning', 'run.started', 'run.validation.failed',
                                 'run.validation.started']},
                    {'daily': {'limit_usd': 100.0, 'used_usd': 0.0, 'remaining_usd': 100.0, 'exceeded': False},
                     'weekly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                     'monthly': {'limit_usd': None, 'used_usd': 0.0, 'remaining_usd': None, 'exceeded': False},
                     'by_agent': {},
                     'by_company': {}}],
 'retry': [{'status': 'completed',
            'erro': None,
            'saida': 'ok',
            'barrado': False,
            'chamadas': 2,
            'run': 'completed',
            'custo': 0.30000000000000004,
            'tools': 0,
            'validado': None,
            'aprovacoes': [],
            'eventos': ['policy.evaluated', 'run.completed', 'run.created', 'run.started']},
           {'daily': {'limit_usd': 100.0, 'used_usd': 0.3, 'remaining_usd': 99.7, 'exceeded': False},
            'weekly': {'limit_usd': None, 'used_usd': 0.3, 'remaining_usd': None, 'exceeded': False},
            'monthly': {'limit_usd': None, 'used_usd': 0.3, 'remaining_usd': None, 'exceeded': False},
            'by_agent': {},
            'by_company': {}}]}


@pytest.mark.parametrize("nome", sorted(CENARIOS))
def test_mesmo_desfecho_que_o_kernel(nome, tmp_path):
    cenario, opcoes = CENARIOS[nome]
    extra = {**opcoes, "gates": opcoes["gates"]()} if "gates" in opcoes else opcoes
    kit = _Kit(Governance, tmp_path / "rt", **extra)
    retrato = kit.retrato(cenario(kit))
    orcamento = {k: v for k, v in kit.budget.status().items() if k != "profile"}
    assert [retrato, orcamento] == DESFECHOS[nome]


def test_run_cancelado_antes_de_comecar_nao_executa(tmp_path):
    """O Kernel executava: conferia o desfecho antes da policy, e não depois."""
    kit = _Kit(Governance, tmp_path)
    gov = _cancelado_na_fila(kit)
    assert (gov.status, gov.blocked_before_start, kit.chamadas) == ("cancelled", True, [])


def test_dois_executores_nao_rodam_o_mesmo_run(tmp_path):
    kit = _Kit(Governance, tmp_path)
    run, _ = kit.gov.admit(RunRequest(task="x"))
    largada, resultados = threading.Barrier(4), []

    def tenta():
        largada.wait()
        try:
            resultados.append(kit.gov.continue_run(run.id, executor=kit.executor()).status)
        except GovernanceStateError:
            resultados.append("recusado")

    threads = [threading.Thread(target=tenta) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(kit.chamadas) == 1
    # Quem perde é recusado ou, se já tinha lido "queued", recebe o estado do run.
    assert len(resultados) == 4 and "completed" in resultados
    assert set(resultados) <= {"completed", "running", "recusado"}


# ── hooks ────────────────────────────────────────────────────────────────────


def test_hook_quebrado_falha_fechado():
    def quebra():
        raise ValueError("bug")

    with pytest.raises(InputCheckError, match="ValueError: bug"):
        fail_closed(quebra)()
    with pytest.raises(OutputCheckError, match="ValueError: bug"):
        fail_closed(quebra, saida=True)()


def test_kill_switch_impede_a_chamada_ao_modelo(tmp_path):
    hook, = pre_hooks(tmp_path)
    hook()
    RuntimeControl(root=tmp_path).set_kill_switch(True)
    with pytest.raises(InputCheckError, match=KILL_SWITCH):
        hook()


def test_agentes_e_times_do_bauer_so_usam_hooks_protegidos(tmp_path):
    from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter

    adapter = AgnoRuntimeAdapter(adapter_config={"workspace": str(tmp_path)}, runtime_policy_root=tmp_path)
    membro = {"id": "m", "name": "M", "provider": "openrouter", "model": "x/y", "api_key": "k",
              "tools": ["read_file"]}
    agente = adapter._build_agent(spec=membro)
    time = adapter._build_team({"id": "t", "members": [membro], "supervisor": membro})
    assert isinstance(agente, Agent)
    for dono in (agente, time):
        assert dono.pre_hooks and dono.post_hooks
        assert all(getattr(h, "bauer_fail_closed", False) for h in [*dono.pre_hooks, *dono.post_hooks])


# ── cancelamento entre processos ─────────────────────────────────────────────


def test_cancelar_no_banco_cancela_no_agno(tmp_path, monkeypatch):
    from agno.exceptions import RunCancelledException
    from agno.run.cancel import get_cancellation_manager, raise_if_cancelled, register_member_run

    from bauer.agno_runtime import cancellation

    monkeypatch.setattr(cancellation, "INTERVALO_S", 0.0)
    gerente = cancellation.manager()
    assert get_cancellation_manager() is gerente and cancellation.manager() is gerente
    run = RunManager(root=tmp_path).create_run(session_id="s", status="running")
    with gerente.vigia(run.id, tmp_path):
        gerente.register_run(run.id)
        register_member_run(run.id, "membro")
        raise_if_cancelled(run.id)
        raise_if_cancelled("membro")
        RunManager(root=tmp_path).cancel_run(run.id)  # outra instância, como outro processo
        with pytest.raises(RunCancelledException):
            raise_if_cancelled("membro")
        with pytest.raises(RunCancelledException):
            raise_if_cancelled(run.id)
    assert run.id not in gerente._vigiados and "membro" not in gerente._time_de


# ── trava de arquitetura ─────────────────────────────────────────────────────

#: únicos lugares que podem iniciar uma execução do Agno
PODE_CHAMAR_O_AGNO = {
    "core/runtime/adapters/agno_adapter.py": {"agent.run", "team.run"},
    "core/runtime/agno_workflows.py": {"workflow.run"},
    # AgentOS: retoma um run pausado depois da decisão humana, já reivindicada
    "agentos_approval_coordinator.py": {"agent.continue_run"},
}


def test_so_o_runtime_inicia_execucao_do_agno():
    padrao = re.compile(r"\b(agent|team|workflow)\.(?:a)?(run|continue_run|print_response)\(")
    achados: dict[str, set[str]] = {}
    for py in RAIZ.rglob("*.py"):
        texto = py.read_text(encoding="utf-8")
        if "agno" not in texto:
            continue
        for linha in texto.splitlines():
            nua = linha.strip()
            if not nua.startswith("#") and "``" not in nua and (m := padrao.search(nua)):
                achados.setdefault(py.relative_to(RAIZ).as_posix(), set()).add(f"{m[1]}.{m[2]}")
    fora = {k: v for k, v in achados.items() if v - PODE_CHAMAR_O_AGNO.get(k, set())}
    assert not fora, f"execução do Agno fora do runtime governado: {fora}"
    assert set(achados) == set(PODE_CHAMAR_O_AGNO), "entrada sem uso: retire da lista"


def test_nenhum_hook_cru_e_passado_ao_agno():
    for py in RAIZ.rglob("*.py"):
        texto = py.read_text(encoding="utf-8")
        for m in re.finditer(r"\b(pre|post)_hooks=(\S+)", texto):
            assert m[2].startswith(f"{m[1]}_hooks("), f"{py}: use agno_runtime.hooks ({m[0]})"
