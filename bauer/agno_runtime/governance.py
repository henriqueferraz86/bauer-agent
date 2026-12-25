"""Governança de uma execução, sem máquina de estados (plano 069, fase 4).

O ``RunManager`` é o registro do run e já garante que o primeiro desfecho vence.
Aqui fica só o que o Agno não faz: decidir se a execução pode começar, conferir
isso de novo antes de cada tentativa, avaliar o resultado e fechar o run.

    created -> queued -> running -> completed | failed | cancelled
            \\-> waiting_approval -> queued

Os gates rodam aqui, e não em ``post_hooks``, porque um run do Bauer pode ter
várias chamadas a ``Agent.run`` (as rodadas do laço): reprovar uma rodada
intermediária por "testes falhando" impediria o agente de chegar a corrigi-los.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import time
from typing import Any, Callable, Iterator
from uuid import uuid4

from .schemas import RunOutcome, RunRequest

#: chave reservada em ``run.input`` com o que a policy avaliou na admissão.
#: Mesmo nome usado pelo Kernel: runs admitidos por ele continuam legíveis.
_GOVERNANCA = "_kernel_governance"
_FORA_DO_RESULTADO = {"event", "status", "run_id", "runtime_adapter"}
_EVENTOS_DE_AGENTE = {
    "agent.started", "agent.message.sent", "agent.paused", "agent.resumed", "agent.cancelled",
    "agent.completed", "agent.failed", "task.delegated", "tool.call.requested",
    "tool.call.completed", "tool.call.failed",
}


class GovernanceStateError(RuntimeError):
    """O run não está no estado que a operação exige."""


class GovernanceWiringError(RuntimeError):
    """Governança pedida na config, mas a composição falhou.

    Erro, não aviso: rodar sem governança com a config afirmando o contrário é
    o pior resultado possível.
    """


class Governance:
    def __init__(
        self, *, runs: Any, bus: Any | None = None, policy: Any | None = None, config: Any | None = None,
        evaluator: Any | None = None, control: Any | None = None, approvals: Any | None = None,
        budget: Any | None = None, recovery: Any | None = None, contract: Any | None = None,
        heartbeat: Any | None = None, heartbeat_interval_s: float | None = None,
    ) -> None:
        from ..core.runtime.resilience import INTERVALO_PULSO_PADRAO_S, RunHeartbeat

        self.runs = runs
        self.bus = bus or getattr(runs, "event_bus", None)
        self.policy = policy
        self.config = config
        self.evaluator = evaluator
        self.control = control
        self.approvals = approvals
        self.budget = budget
        self.recovery = recovery
        # Snapshot: relido do disco, o agente poderia desligar a própria exigência.
        self.contract = contract
        self.heartbeat = heartbeat if heartbeat is not None else RunHeartbeat(store=runs.store)
        self.heartbeat_interval_s = (INTERVALO_PULSO_PADRAO_S if heartbeat_interval_s is None
                                     else float(heartbeat_interval_s))

    # ── execução ─────────────────────────────────────────────────────────────

    def execute(self, request: RunRequest, *, executor: Callable[[dict[str, Any]], Any]) -> RunOutcome:
        """Admite, executa, avalia e fecha o run."""
        run, decision, early = self._abre(request)
        if early is not None:
            return early
        return self._conclui(run, _payload(request, run), executor, decision=decision, request=request)

    def admit(self, request: RunRequest) -> tuple[Any, RunOutcome | None]:
        """Só a admissão, para quem precisa do ``run_id`` antes de executar.

        ``early`` preenchido = a governança barrou; não execute. Senão o run está
        em ``queued``: siga com ``continue_run``.
        """
        run, _, early = self._abre(request)
        return (self.runs.get_run(run.id) or run), early

    def continue_run(self, run_id: str, *, extra_input: dict[str, Any] | None = None,
                     executor: Callable[[dict[str, Any]], Any]) -> RunOutcome:
        """Executa um run em ``queued`` (admitido, aprovado ou retomado)."""
        run = self._run(run_id)
        if run.status != "queued":
            raise GovernanceStateError(f"run {run_id} está em {run.status!r}, não em 'queued'")
        guardado = {k: v for k, v in (run.input or {}).items() if k != _GOVERNANCA}
        # A admissão pode ter sido há muito tempo ou em outro processo.
        return self._conclui(run, {**guardado, **(extra_input or {}), "run_id": run.id}, executor,
                             decision=None, request=self._request_guardado(run), revalidar=True)

    def stream(self, request: RunRequest, *,
               executor: Callable[[dict[str, Any]], Iterator[dict[str, Any]]]) -> Iterator[dict[str, Any]]:
        """Como ``execute``, repassando os eventos. O último é ``final``, com o desfecho.

        Sem retry nem replan: o texto já entregue não pode ser recolhido.
        """
        run, decision, early = self._abre(request)
        if early is not None:
            yield {"event": "final", "run": early}
            return
        inicio = time.perf_counter()
        if not self._reivindica(run):
            yield {"event": "final", "run": self._desfecho(run.id, decision)}
            return
        partes: list[str] = []
        meta: dict[str, Any] = {}
        erro: str | None = None
        with self._pulso(run.id):
            try:
                for evento in executor(_payload(request, run)):
                    evento = evento or {}
                    tipo = evento.get("event")
                    if tipo == "message.delta":
                        partes.append(str(evento.get("content", "")))
                        yield {"event": "message.delta", "content": partes[-1]}
                    elif tipo in {"run.started", "run.completed", "run.failed"}:
                        meta.update(evento)
                        if tipo == "run.failed":
                            erro = str(evento.get("error") or "executor failed")
                            break
                    else:
                        if tipo in _EVENTOS_DE_AGENTE:
                            dados = evento.get("data")
                            self._publica(tipo, run, agent_id=evento.get("agent_id"),
                                          tool_name=evento.get("tool_name"), status=evento.get("status"),
                                          message=evento.get("message"),
                                          data=dados if isinstance(dados, dict) else {})
                        yield evento
            except GeneratorExit:
                self._mede(run.id, _sem_controle(meta))
                self._fecha(run.id, "cancelled", inicio, "stream interrompido pelo cliente")
                raise
            except Exception as exc:  # noqa: BLE001 — falha do executor é desfecho, não crash
                erro = str(exc)

            resultado = {"output": "".join(partes), **_sem_controle(meta)}
            self._mede(run.id, resultado)
            if erro is None:
                erro = self._reprovacao(run, request, resultado)
            if erro is not None:
                self._fecha(run.id, "failed", inicio, erro)
            else:
                self._fecha(run.id, "completed", inicio, output=resultado["output"])
        yield {"event": "final", "run": self._desfecho(run.id, decision, output=resultado["output"])}

    def _conclui(self, run: Any, payload: dict[str, Any], executor: Callable[[dict[str, Any]], Any], *,
                 decision: Any, request: RunRequest, revalidar: bool = False) -> RunOutcome:
        inicio = time.perf_counter()
        max_replans = max(0, int(getattr(self.evaluator, "max_replans", 0) or 0)) if self.evaluator else 0
        tentativas = replans = 0
        anterior: str | None = None
        if revalidar:
            decision, barrado = self._barra(run, request)
            if barrado is not None:
                return barrado
        if not self._reivindica(run):
            return self._desfecho(run.id, decision)
        with self._pulso(run.id):
            while True:
                try:
                    resultado = executor(payload) or {}
                except Exception as exc:  # noqa: BLE001 — falha do executor é desfecho, não crash
                    resultado = {**getattr(exc, "partial_metrics", {}), "status": "failed", "error": str(exc)}
                self._mede(run.id, resultado)
                saida = resultado.get("output")
                if self._terminou(run.id):  # cancelado por fora durante a execução
                    self._libera_orcamento(run.id)
                    return self._desfecho(run.id, decision)
                if resultado.get("status") == "cancelled":
                    self._fecha(run.id, "cancelled", inicio, str(resultado.get("error") or "cancelado"))
                    return self._desfecho(run.id, decision, output=saida)

                if resultado.get("status") == "failed" or resultado.get("event") == "run.failed":
                    erro = str(resultado.get("error") or "executor failed")
                    if tentativas >= max(0, int(request.max_retries or 0)):
                        self._fecha(run.id, "failed", inicio, erro)
                        return self._desfecho(run.id, decision, output=saida)
                    tentativas += 1
                    self._publica("run.state.changed", run, status="retrying", message=erro,
                                  data={"attempt": tentativas})
                    if request.retry_backoff_s > 0:
                        time.sleep(request.retry_backoff_s * tentativas)
                else:
                    motivo = self._reprovacao(run, request, resultado)
                    if motivo is None:
                        self._fecha(run.id, "completed", inicio, output=saida)
                        return self._desfecho(run.id, decision, output=saida)
                    assinatura = _assinatura(resultado)
                    esteril = bool(replans) and assinatura == anterior
                    if esteril:
                        self._publica("run.progress.warning", run, status="running",
                                      message="replan não mudou nada: mesma saída depois do feedback do gate",
                                      data={"code": "plano_sem_mudanca", "replans": replans})
                        motivo += (f" (replan {replans} devolveu a mesma saída — o "
                                   "feedback não foi incorporado)")
                    if esteril or replans >= max_replans or self._terminou(run.id):
                        self._fecha(run.id, "failed", inicio, motivo)
                        return self._desfecho(run.id, decision, output=saida)
                    anterior, tentativas = assinatura, 0
                    replans += 1
                    motivo = motivo.removeprefix("quality gate: ")
                    self._publica("run.replanning", run, status="running", message=motivo,
                                  data={"attempt": replans, "max_replans": max_replans})
                    payload = {**payload, "replan_feedback": motivo, "replan_attempt": replans}

                # Nova tentativa é trabalho novo: a governança pode ter mudado.
                _, barrado = self._barra(run, request, inicio=inicio)
                if barrado is not None:
                    return barrado

    # ── admissão ─────────────────────────────────────────────────────────────

    def _abre(self, request: RunRequest) -> tuple[Any, Any, RunOutcome | None]:
        rota = select_decision(request, self.config, self.runs) or {}
        entrada = {**request.input, **({"task": request.task} if request.task else {})}
        if rota:
            entrada["decision"] = rota
            request.metadata.setdefault("decision", rota)
        guardado = _persistable(entrada)
        if request.autonomous:
            guardado["autonomous"] = True
            guardado["task_contract"] = self.contract is not None
        # Precisa sobreviver ao processo, para ser reavaliado na continuação.
        guardado[_GOVERNANCA] = {"operation": request.operation,
                                 "metadata": _persistable(dict(request.metadata))}
        run = self.runs.create_run(
            session_id=request.session_id or f"session-{uuid4()}",
            agent_id=str(rota.get("agent_id") or request.agent_id),
            runtime_adapter=request.runtime_adapter or str(rota.get("runtime") or "") or "agno",
            input=guardado, status="created",
        )
        if rota:
            self._publica("decision.selected", run, status=str(rota.get("profile") or "balanced"),
                          message=str(rota.get("reason") or "decisão estruturada selecionada"), data=rota)
        decision, barrado = self._barra(run, request, admissao=True)
        if barrado is None:
            self.runs.update_run(run.id, status="queued", expected_status="created")
            if self._terminou(run.id):
                barrado = self._desfecho(run.id, decision)
        return run, decision, barrado

    def _barra(self, run: Any, request: RunRequest, *, admissao: bool = False,
               inicio: float | None = None) -> tuple[Any, RunOutcome | None]:
        """Kill-switch, policy (com orçamento) e aprovação. ``None`` = pode executar."""
        if self.control is not None and self.control.kill_switch_enabled():
            self._fecha(run.id, "cancelled", inicio, "runtime kill switch ativo")
            return None, self._desfecho(run.id)
        decision = self._avalia_policy(request, run)
        acao = getattr(decision, "action", None)
        if acao == "deny":
            self._fecha(run.id, "failed", inicio, f"policy deny: {decision.reason}")
            return decision, self._desfecho(run.id, decision)
        if acao == "ask" and (admissao or not self._ja_aprovado(run, request.operation)):
            return decision, self._pede_aprovacao(run, request, decision, decision.reason, decision.risk_level)
        motivo = _exige_aprovacao(self.contract) if admissao else ""
        if motivo:
            risco = str(getattr(self.contract, "risk_level", "") or "medium")
            return decision, self._pede_aprovacao(run, request, decision, motivo, risco, origem="task_contract")
        return decision, None

    def _avalia_policy(self, request: RunRequest, run: Any) -> Any:
        if self.policy is None:
            return None
        decision = self.policy.evaluate(request.operation, {
            **request.metadata, **request.input, "agent_id": run.agent_id, "run_id": run.id})
        self._publica("policy.evaluated", run, status=decision.action, message=decision.reason,
                      data={"operation": request.operation, "risk_level": decision.risk_level,
                            "matched_rules": list(decision.matched_rules)})
        return decision

    def _pede_aprovacao(self, run: Any, request: RunRequest, decision: Any, motivo: str, risco: str,
                        *, origem: str = "") -> RunOutcome:
        atual = self.runs.update_run(run.id, status="waiting_approval")
        if atual.status != "waiting_approval":
            return self._desfecho(run.id, decision)
        if self.approvals is None:
            self._publica("approval.requested", run, message=motivo,
                          data={"operation": request.operation, **({"origem": origem} if origem else {})})
            return self._desfecho(run.id, decision)
        registro = self.approvals.request(
            operation=request.operation, tool_name="kernel", reason=motivo, risk_level=risco,
            payload={**request.metadata, **request.input, "agent_id": run.agent_id, "run_id": run.id,
                     **({"origem": origem} if origem else {})},
            run_id=run.id, session_id=run.session_id,
        )
        desfecho = self._desfecho(run.id, decision, approval_id=registro.id)
        if desfecho.status in {"queued", "running"}:
            # Aprovado entre o pedido e esta releitura. Para quem admitiu, o
            # desfecho é "aguardando": quem continua é o fluxo de aprovação.
            desfecho.status = "waiting_approval"
        return desfecho

    def _ja_aprovado(self, run: Any, operation: str) -> bool:
        """Já há aprovação humana deste run para ``operation``? Sem prova, não."""
        if self.approvals is None:
            atual = self.runs.get_run(run.id) or run
            return bool(((atual.input or {}).get(_GOVERNANCA) or {}).get("approved_by_resume"))
        try:
            registros = self.approvals.list("approved")
        except Exception as exc:  # noqa: BLE001
            _suprime("approval_lookup", exc)
            return False
        return any(r.run_id == run.id and r.tool_name == "kernel" and r.operation == operation
                   for r in registros)

    def _request_guardado(self, run: Any) -> RunRequest:
        guardado = dict(run.input or {})
        gov = guardado.pop(_GOVERNANCA, None) or {}
        metadata = gov.get("metadata")
        return RunRequest(
            session_id=str(run.session_id or ""), agent_id=str(run.agent_id or "default"), input=guardado,
            operation=str(gov.get("operation") or "runtime.execute"),
            metadata=dict(metadata) if isinstance(metadata, dict) else {},
        )

    # ── aprovação, cancelamento e recuperação ────────────────────────────────

    def approve(self, approval_id: str, *, continue_with: dict[str, Any] | None = None,
                executor: Callable[[dict[str, Any]], Any] | None = None,
                scope: str = "once") -> RunOutcome | dict[str, Any]:
        """Aprova e libera o run. Com ``executor``, também o executa."""
        registro, mudou = self._approvals().resolve_for_run(
            approval_id, "approved", scope=scope, run_status="queued")
        if not registro.run_id:
            return {"approval_id": approval_id, "status": "approved", "run_id": None, "scope": registro.scope}
        run = self._run(registro.run_id)
        liberado = {"approval_id": approval_id, "run_id": run.id, "status": run.status, "scope": registro.scope}
        if not mudou:
            return liberado
        self._publica("run.state.changed", run, status=run.status, message="approval accepted")
        if executor is None:
            return liberado
        try:
            return self.continue_run(run.id, extra_input=continue_with, executor=executor)
        except GovernanceStateError:
            return liberado
        except Exception as exc:
            # Aprovação humana não pode virar no-op silencioso.
            self._fecha(run.id, "failed", None,
                        f"falha ao continuar após aprovação: {type(exc).__name__}: {exc}")
            raise

    def deny(self, approval_id: str) -> dict[str, Any]:
        return self._rejeita(approval_id, "denied")

    def expire_approval(self, approval_id: str) -> dict[str, Any]:
        return self._rejeita(approval_id, "expired")

    def _rejeita(self, approval_id: str, status: str) -> dict[str, Any]:
        registro, mudou = self._approvals().resolve_for_run(approval_id, status, run_status="failed")
        run = self.runs.get_run(registro.run_id) if registro.run_id and mudou else None
        if run is not None:
            if run.status == "failed":
                self.runs._publish_status_event(run)
            self._libera_orcamento(run.id)
        return {"approval_id": approval_id, "status": status, "run_id": registro.run_id, "scope": registro.scope}

    def resume(self, run_id: str) -> dict[str, Any]:
        """``paused`` ou ``waiting_approval`` -> ``queued``."""
        run = self._run(run_id)
        if run.status not in {"paused", "waiting_approval"}:
            raise GovernanceStateError(f"run {run_id} está em {run.status!r} e não pode ser retomado")
        if run.status == "waiting_approval" and self.approvals is None:
            # Sem ApprovalManager, retomar É a decisão humana.
            gov = {**((run.input or {}).get(_GOVERNANCA) or {}), "approved_by_resume": True}
            self.runs.update_run(run.id, input={**(run.input or {}), _GOVERNANCA: gov})
        atual = self.runs.update_run(run.id, status="queued", expected_status=run.status)
        self._publica("run.state.changed", run, status=atual.status, message=f"resumed from {run.status}")
        return {"run_id": run_id, "status": atual.status}

    def cancel(self, run_id: str) -> dict[str, Any]:
        """Cancela o run; em run já encerrado, devolve o desfecho que vale."""
        self._run(run_id)
        try:
            status = self.runs.cancel_run(run_id).status
        except ValueError:
            status = self._run(run_id).status
            if not self._terminou(run_id):
                raise
        if self.approvals is not None:
            for registro in self.approvals.list("pending"):
                if registro.run_id == run_id:
                    with contextlib.suppress(ValueError):  # decidida por alguém neste instante
                        self.expire_approval(registro.id)
        self._libera_orcamento(run_id)
        return {"run_id": run_id, "status": status}

    def recover(self, *, max_age_s: int = 900) -> list[dict[str, Any]]:
        """Runs presos há mais de ``max_age_s`` sem pulso viram ``failed``."""
        from ..core.runtime.resilience import RuntimeRecovery

        recuperados = (self.recovery or RuntimeRecovery(store=self.runs.store)).recover_stuck_runs(
            max_age_s=max_age_s)
        for item in recuperados:
            if str(item.get("status") or "") in {"failed", "cancelled"}:
                self._libera_orcamento(str(item.get("run_id") or item.get("id") or ""))
        return recuperados

    # ── registro ─────────────────────────────────────────────────────────────

    def _reivindica(self, run: Any) -> bool:
        """``queued`` -> ``running``, atômico: dois processos não executam o mesmo run.

        ``False`` = encerrado por fora antes de começar (ex.: cancelado na fila).
        """
        from ..core.runtime.run_manager import TERMINAL_RUN_STATUSES, Run

        dados, _, mudou = self.runs.store.patch_record(
            "runs", run.id, {"status": "running"},
            forbidden_statuses=TERMINAL_RUN_STATUSES, expected_status="queued")
        if not mudou:
            if dados.get("status") in TERMINAL_RUN_STATUSES:
                self._libera_orcamento(run.id)
                return False
            raise GovernanceStateError(f"run {run.id} já está em {dados.get('status')!r}")
        self.runs._publish_status_event(Run(**dados))
        return True

    def _fecha(self, run_id: str, status: str, inicio: float | None, erro: str | None = None, *,
               output: Any = None) -> None:
        """Único ponto que encerra um run. O ``RunManager`` preserva desfecho anterior."""
        if inicio is not None:
            self.runs.update_run(run_id, elapsed_seconds=max(0.0, time.perf_counter() - inicio))
        if status == "completed":
            run = self.runs.complete_run(run_id, output={"output": output})
            self._registra_custo(run)
            return
        self.runs.update_run(run_id, status=status, error=erro)
        self._libera_orcamento(run_id)

    def _reprovacao(self, run: Any, request: Any, resultado: dict[str, Any]) -> str | None:
        """Roda os gates; devolve o motivo da reprovação ou ``None``."""
        if self.evaluator is None or self._terminou(run.id):
            return None
        self._publica("run.validation.started", run, status="running",
                      data={"gates": [getattr(g, "name", "gate") for g in getattr(self.evaluator, "gates", [])]})
        veredito = self.evaluator.evaluate(run_id=run.id, request=request, result=resultado)
        passou = bool(getattr(veredito, "passed", False))
        gates = [{"gate": str(getattr(g, "gate", "gate")), "passed": bool(getattr(g, "passed", False)),
                  "reason": str(getattr(g, "reason", "") or "")} for g in getattr(veredito, "gates", [])]
        self.runs.update_run(run.id, validation_passed=passou, validation_results=gates)
        if passou:
            return None
        motivo = str(getattr(veredito, "reason", "") or "")
        self._publica("run.validation.failed", run, status="running", message=motivo,
                      data={"reprovados": [g["gate"] for g in gates if not g["passed"]]})
        return f"quality gate: {motivo}"

    def _mede(self, run_id: str, resultado: dict[str, Any]) -> None:
        """Soma o uso de uma tentativa, inclusive da que falhou."""
        custo = resultado.get("cost_estimate")
        campos = {"cost_estimate": custo if custo is not None else resultado.get("cost_usd"),
                  "executor_elapsed_seconds": resultado.get("elapsed_seconds"),
                  "tool_calls_count": resultado.get("tool_calls_count"),
                  "llm_calls_count": resultado.get("llm_calls_count")}
        somas: dict[str, float | int] = {}
        for campo, valor in campos.items():
            if valor is None:
                continue
            try:
                somas[campo] = max(0, int(valor)) if campo.endswith("_count") else max(0.0, float(valor))
            except (TypeError, ValueError) as exc:
                _suprime(f"metrics.{campo}", exc)
        conhecido = resultado.get("usage_known")
        if somas or conhecido is not None:
            run = self.runs.accumulate_metrics(
                run_id, increments=somas, usage_known=None if conhecido is None else bool(conhecido))
            if "cost_estimate" in somas:
                self._registra_custo(run)

    def _registra_custo(self, run: Any) -> None:
        if self.budget is None:
            return
        try:
            self.budget.record_run_cost(run_id=run.id, agent_id=run.agent_id, company_id=None,
                                        cost_usd=run.cost_estimate or 0.0, metadata={"source": "kernel"})
        except Exception as exc:  # noqa: BLE001 — contabilidade não muda o desfecho
            _suprime("record_cost", exc)

    def _libera_orcamento(self, run_id: str) -> None:
        if self.budget is None or not run_id:
            return
        try:
            run = self.runs.get_run(run_id)
            if run is not None and run.cost_estimate is not None:
                self._registra_custo(run)
            self.budget.release_run_reservation(run_id)
        except Exception as exc:  # noqa: BLE001 — contabilidade não muda o desfecho
            _suprime("release_budget", exc)

    def _terminou(self, run_id: str) -> bool:
        from ..core.runtime.run_manager import TERMINAL_RUN_STATUSES

        return self._run(run_id).status in TERMINAL_RUN_STATUSES

    def _run(self, run_id: str) -> Any:
        run = self.runs.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        return run

    def _approvals(self) -> Any:
        if self.approvals is None:
            raise ValueError("ApprovalManager não configurado")
        return self.approvals

    def _pulso(self, run_id: str) -> Any:
        """Sinal de vida enquanto o executor ou os gates bloqueiam."""
        if self.heartbeat is None or self.heartbeat_interval_s <= 0:
            return contextlib.nullcontext()
        return self.heartbeat.pulso(run_id, intervalo_s=self.heartbeat_interval_s)

    def _publica(self, tipo: str, run: Any, *, agent_id: Any = None, tool_name: Any = None,
                 status: Any = None, message: Any = None, data: dict[str, Any] | None = None) -> None:
        if self.bus is None:
            return
        try:
            self.bus.publish(tipo, run_id=run.id, session_id=run.session_id, agent_id=agent_id or run.agent_id,
                             tool_name=tool_name, status=status, message=message, data=data or {})
        except Exception as exc:  # noqa: BLE001 — telemetria não derruba o run
            _suprime("publish", exc)

    def _desfecho(self, run_id: str, decision: Any = None, *, output: Any = None,
                  approval_id: str | None = None) -> RunOutcome:
        run = self._run(run_id)
        return RunOutcome(
            run_id=run_id, session_id=run.session_id, status=run.status,
            output=output if output is not None else (run.output or {}).get("output"), error=run.error,
            policy_action=getattr(decision, "action", None), policy_reason=getattr(decision, "reason", None),
            approval_id=approval_id, trajectory=[run.status],
        )


# ── funções de apoio ─────────────────────────────────────────────────────────


def _suprime(onde: str, exc: BaseException) -> None:
    from ..logging_config import log_suppressed

    log_suppressed(f"governance.{onde}", exc)


def _sem_controle(meta: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in meta.items() if k not in _FORA_DO_RESULTADO}


def _payload(request: RunRequest, run: Any) -> dict[str, Any]:
    payload = {**request.input, "run_id": run.id}
    if request.task:
        payload.setdefault("task", request.task)
    rota = request.decision or request.metadata.get("decision")
    if rota:
        payload["decision"] = rota
    return payload


def _persistable(data: dict[str, Any]) -> dict[str, Any]:
    """Cópia JSON-serializável do payload — objetos vivos (client, callables)
    viram marcador. O payload ORIGINAL segue intacto para o adapter; só o que
    vai para o state store é saneado."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        try:
            json.dumps(value)
            out[key] = value
        except (TypeError, ValueError):
            out[key] = f"<non-serializable: {type(value).__name__}>"
    return out


def select_decision(request: RunRequest, config: Any, runs: Any) -> dict[str, Any] | None:
    """Seleciona uma rota estruturada na admissão.

    O Jev é consultado somente quando explicitamente habilitado. Toda
    decisão vira metadado auditável; policy, approval, budget e gates
    continuam sendo as autoridades para permitir ou executar efeitos.
    """
    if request.decision:
        return dict(request.decision)
    if request.metadata.get("decision"):
        return dict(request.metadata["decision"])
    decision_cfg = getattr(config, "decision", None)
    if not bool(getattr(decision_cfg, "jev_enabled", False)):
        return None
    message = request.task or str(
        request.input.get("message") or request.input.get("task") or ""
    ).strip()
    if not message:
        return None
    try:
        from ..decision_router import decide_with_fallback
        from ..routing_runtime import decision_catalog, route_event_data
        from ..model_router import profiles_from_config
        from ..decision_memory import DecisionMemory

        profiles = profiles_from_config(config)
        workspace = request.metadata.get("workspace") or request.input.get("workspace")
        teams, agents, tools = decision_catalog(workspace)
        root = getattr(getattr(runs, "store", None), "root", None)
        memory = DecisionMemory(db_path=(root / "decisions.db") if root else ":memory:")
        selected = decide_with_fallback(
            message,
            profiles,
            config,
            teams=teams,
            agents=agents,
            available_tools=tools,
            decision_memory=memory,
            session_id=request.session_id or None,
        )
        return route_event_data(selected)
    except Exception as exc:  # noqa: BLE001 — decisão é fallback do planejamento
        try:
            from ..logging_config import log_suppressed
            log_suppressed("governance.select_decision", exc)
        except Exception as log_exc:
            _ = log_exc
        return None


def evaluator_from_config(cfg: Any, *, workspace: "str | None" = None):
    """Evaluator montado a partir do config; None quando desligado.

    Aceita o config inteiro ou só a seção. ``workspace`` habilita os gates que
    precisam olhar o projeto — hoje o de testes (S11), que sem ele não teria
    onde rodar.
    """
    ksec = getattr(cfg, "kernel", cfg)
    if not bool(getattr(ksec, "evaluator_enabled", False)):
        return None
    from .evaluator import DEFAULT_GATES, Evaluator

    gates = list(DEFAULT_GATES)
    if workspace:
        from ..core.task import TaskContract
        contrato = TaskContract.descobrir(workspace)
        # ScopeGate entra sozinho quando HÁ contrato com escopo: quem escreveu o
        # perímetro quer que ele valha, sem precisar ligar uma segunda flag.
        if contrato is not None and contrato.tem_escopo:
            from .gates import ScopeGate
            gates.append(ScopeGate(workspace, contrato))
        if contrato is not None:
            # Os dois que só fazem sentido com contrato — e por isso não
            # precisam de flag: escrever um contrato de tarefa JÁ é o opt-in.
            # O contrato é passado como SNAPSHOT (lido aqui, antes do run):
            # reler do disco depois deixaria o agente reescrever o próprio
            # critério de aprovação.
            from .gates import AcceptanceGate, DiffGate
            gates.append(DiffGate(workspace, contrato))
            gates.append(AcceptanceGate(
                contrato, workspace,
                timeout_s=int(contrato.validation.timeout_seconds or 600)))
        # SecretsGate vale SEMPRE que há workspace: segredo no diff não depende
        # de a tarefa ter contrato, e é o único gate cujo custo de falso-negativo
        # (credencial commitada) não tem desfazer.
        from .gates import SecretsGate
        gates.append(SecretsGate(workspace))
        if bool(getattr(ksec, "tests_gate", False)):
            from .gates import TestsGate
            # o contrato manda no teto de tempo — é ele que conhece a tarefa;
            # o config é o default de quem não declarou contrato
            timeout = int(getattr(ksec, "tests_gate_timeout_s", 600) or 600)
            if contrato is not None:
                timeout = int(contrato.validation.timeout_seconds or timeout)
            gates.append(TestsGate(
                workspace, timeout_s=timeout,
                modo=str(getattr(ksec, "tests_gate_mode", "regressao") or "regressao"),
            ))
    return Evaluator(gates, max_replans=int(getattr(ksec, "max_replans", 1) or 0))


#: Níveis de risco que, sozinhos, param a tarefa para um humano decidir.
#: `high` e `critical` só; `medium` é o DEFAULT do contrato e parar em tudo que
#: não declarou risco transformaria a governança num pedido de confirmação por run.
_RISCO_QUE_PEDE_HUMANO = {"high", "critical"}


def _exige_aprovacao(contrato: Any) -> str:
    """Motivo da parada, ou "" para seguir. Duas portas independentes.

    `requires_approval: true` é a explícita — quem escreveu quer que pare.
    `risk_level: high|critical` é a implícita: declarar risco alto e não parar
    faria o campo ser decoração, que é exatamente o que ele era antes disto.
    """
    if contrato is None:
        return ""
    if bool(getattr(contrato, "requires_approval", False)):
        return "o contrato da tarefa exige aprovação humana (requires_approval)"
    risco = str(getattr(contrato, "risk_level", "") or "").lower()
    if risco in _RISCO_QUE_PEDE_HUMANO:
        return f"o contrato declara risk_level '{risco}'"
    return ""


def _assinatura(result: dict[str, Any]) -> str:
    """Digest da saída de uma passada — a base do sinal "replan não mudou nada".

    Só o texto e a contagem de tools: custo e duração variam entre execuções
    idênticas, e incluí-los faria toda passada parecer diferente, que é
    exatamente o oposto do que o sinal precisa detectar.
    """
    bruto = f"{result.get('output') or ''}\0{result.get('tool_calls_count') or 0}"
    return hashlib.sha256(bruto.encode("utf-8", "replace")).hexdigest()


def require_governance(cfg: Any, build_fn: Callable[[], Any], *, label: str) -> Any | None:
    """``None`` se desligada na config; senão ``build_fn()``, e falha vira erro claro."""
    if not bool(getattr(getattr(cfg, "kernel", None), "enabled", False)):
        return None
    try:
        return build_fn()
    except Exception as exc:
        raise GovernanceWiringError(
            f"kernel.enabled: true, mas a composição da governança falhou em {label}: "
            f"{type(exc).__name__}: {exc}. Corrija a config ou desligue kernel.enabled — "
            "rodar ingovernado em silêncio não é opção.") from exc


def build_governance(cfg: Any | None = None, *, root: str = "memory/runtime", workspace: str = "workspace",
                     with_policy: bool = True, bus: Any = None, effect_barrier: Any = None) -> Governance:
    """Composição de produção. ``bus``: reaproveita o do chamador, com os inscritos dele."""
    from ..core.events.bus import EventBus
    from ..core.policy.approvals import ApprovalManager
    from ..core.runtime.autonomy import BudgetManager
    from ..core.runtime.resilience import RuntimeControl, RuntimeRecovery
    from ..core.runtime.run_manager import RunManager
    from ..core.runtime.state_store import SqliteStateStore
    from ..core.task import TaskContract

    store = getattr(bus, "store", None) or SqliteStateStore(root)
    bus = bus or EventBus(store=store)
    policy = None
    if with_policy:
        from ..core.policy.engine import PolicyEngine

        policy = PolicyEngine(workspace=workspace, runtime_root=root)
    return Governance(
        runs=RunManager(store=store, event_bus=bus, effect_barrier=effect_barrier), bus=bus, policy=policy,
        config=cfg, contract=TaskContract.descobrir(workspace) if workspace else None,
        evaluator=evaluator_from_config(cfg, workspace=workspace),
        heartbeat_interval_s=getattr(getattr(cfg, "kernel", None), "heartbeat_interval_s", None),
        control=RuntimeControl(store=store), approvals=ApprovalManager(root=root, event_bus=bus),
        budget=BudgetManager(root=root),
        recovery=RuntimeRecovery(store=store, effect_barrier=effect_barrier),
    )
