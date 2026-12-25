"""Bauer Kernel — Sprint 1 (fachada + máquina de estados + flag).

O Kernel COMPÕE RunManager/PolicyEngine/EventBus existentes — estes testes
verificam a ordem do ciclo de vida, a legalidade das transições e que o
caminho legado (queued→running→completed) permanece intocado.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from bauer.core.events.bus import EventBus
from bauer.core.kernel import BauerKernel, KernelRequest, KernelStateError, kernel_enabled
from bauer.core.kernel.states import KERNEL_TRANSITIONS, can_transition, ensure_transition
from bauer.core.runtime.run_manager import RUN_STATUSES, RunManager
from bauer.core.runtime.state_store import JsonlStateStore


@pytest.fixture
def kit(tmp_path: Path):
    store = JsonlStateStore(tmp_path / "runtime")
    bus = EventBus(store=store)
    runs = RunManager(store=store, event_bus=bus)
    return store, bus, runs


def _ok_executor(payload):
    return {"status": "completed", "output": f"ok:{payload.get('task', '')}"}


# ─── máquina de estados ───────────────────────────────────────────────────────


def test_legacy_statuses_still_present():
    """Retrocompat: nenhum status legado saiu da tupla (consumidores existentes)."""
    for s in ("queued", "running", "waiting_approval", "completed", "failed", "cancelled"):
        assert s in RUN_STATUSES


def test_terminal_states_have_no_exit():
    for terminal in ("completed", "failed", "cancelled"):
        assert KERNEL_TRANSITIONS[terminal] == set()


def test_can_transition_happy_path():
    for a, b in [("created", "planning"), ("planning", "policy_check"),
                 ("policy_check", "queued"), ("queued", "running"),
                 ("running", "evaluating"), ("evaluating", "completed"),
                 ("running", "completed")]:
        assert can_transition(a, b), f"{a} → {b} deveria ser legal"


def test_illegal_transition_raises():
    with pytest.raises(KernelStateError):
        ensure_transition("created", "running")  # pula planning/policy/queued
    with pytest.raises(KernelStateError):
        ensure_transition("completed", "running")  # terminal não sai


def test_replan_and_recovery_paths_are_legal():
    assert can_transition("evaluating", "planning")      # replan
    assert can_transition("running", "retrying")
    assert can_transition("retrying", "queued")
    assert can_transition("running", "paused")
    assert can_transition("paused", "queued")
    assert can_transition("waiting_approval", "queued")  # aprovação concedida


# ─── ciclo de vida via fachada ───────────────────────────────────────────────


def test_execute_happy_path_traverses_states(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus)
    out = kernel.execute(KernelRequest(task="diga oi", agent_id="a1"),
                         executor=_ok_executor)
    assert out.ok and out.status == "completed"
    assert out.output == "ok:diga oi"
    assert out.trajectory == ["created", "planning", "policy_check", "queued",
                              "running", "completed"]
    # persistido de verdade no RunManager existente
    run = runs.get_run(out.run_id)
    assert run is not None and run.status == "completed"


def test_execute_publishes_state_events(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus)
    out = kernel.execute(KernelRequest(task="x"), executor=_ok_executor)
    types = [e.event_type for e in bus.list_events(run_id=out.run_id)]
    assert "run.created" in types
    assert "run.state.changed" in types   # planning/policy_check auditáveis
    assert "run.started" in types
    assert "run.completed" in types


def test_executor_exception_fails_run(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus)

    def _boom(payload):
        raise RuntimeError("provider caiu")

    out = kernel.execute(KernelRequest(task="x"), executor=_boom)
    assert out.status == "failed" and "provider caiu" in (out.error or "")
    run = runs.get_run(out.run_id)
    assert run.status == "failed"
    assert run.elapsed_seconds is not None and run.elapsed_seconds > 0
    assert run.usage_known is None


def test_executor_failed_result_fails_run(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus)
    out = kernel.execute(
        KernelRequest(task="x"),
        executor=lambda p: {"status": "failed", "error": "sem tokens"},
    )
    assert out.status == "failed" and "sem tokens" in (out.error or "")


# ─── governança (policy no ciclo de vida) ────────────────────────────────────


class _StubPolicy:
    def __init__(self, action: str, reason: str = "stub"):
        self._action, self._reason = action, reason
        self.seen: list[str] = []

    def evaluate(self, operation, payload=None):
        from bauer.core.policy.engine import PolicyDecision
        self.seen.append(operation)
        return PolicyDecision(action=self._action, reason=self._reason,
                              risk_level="low", matched_rules=["stub"])


def test_policy_deny_fails_before_execution(kit):
    _, bus, runs = kit
    called = {"n": 0}

    def _exec(payload):
        called["n"] += 1
        return {"status": "completed", "output": "x"}

    kernel = BauerKernel(runs=runs, bus=bus, policy=_StubPolicy("deny", "bloqueado"))
    out = kernel.execute(KernelRequest(task="rm -rf"), executor=_exec)
    assert out.status == "failed" and out.policy_action == "deny"
    assert "bloqueado" in (out.error or "")
    assert called["n"] == 0  # NUNCA executou


def test_policy_ask_parks_in_waiting_approval(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus, policy=_StubPolicy("ask"))
    out = kernel.execute(KernelRequest(task="deploy"), executor=_ok_executor)
    assert out.status == "waiting_approval" and out.policy_action == "ask"
    types = [e.event_type for e in bus.list_events(run_id=out.run_id)]
    assert "approval.requested" in types and "policy.evaluated" in types


def test_policy_allow_executes(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus, policy=_StubPolicy("allow"))
    out = kernel.execute(KernelRequest(task="ls", operation="filesystem.read"),
                         executor=_ok_executor)
    assert out.ok and out.policy_action == "allow"


# ─── evaluator hook (Sprint 5 — aqui só o contrato) ──────────────────────────


class _StubEvaluator:
    def __init__(self, passed: bool):
        self._passed = passed
        self.gates = [type("_Gate", (), {"name": "stub_gate"})()]

    def evaluate(self, *, run_id, request, result):
        class _V:
            passed = self._passed
            reason = "gate reprovado"
        verdict = _V()
        verdict.gates = [type("_Result", (), {
            "gate": "stub_gate", "passed": self._passed, "reason": "",
        })()]
        return verdict


def test_evaluator_gate_blocks_completion(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus, evaluator=_StubEvaluator(False))
    def metered_executor(payload):
        return {"status": "completed", "output": "ok", "cost_estimate": 0.25,
                "tool_calls_count": 3, "usage_known": True, "llm_calls_count": 2,
                "elapsed_seconds": 0.1}

    out = kernel.execute(KernelRequest(task="x"), executor=metered_executor)
    assert out.status == "failed" and "quality gate" in (out.error or "")
    assert "evaluating" in out.trajectory
    run = runs.get_run(out.run_id)
    assert run.validation_passed is False
    assert run.validation_results == [{"gate": "stub_gate", "passed": False, "reason": ""}]
    assert run.cost_estimate == 0.25
    assert run.tool_calls_count == 3
    assert run.usage_known is True
    assert run.llm_calls_count == 2
    assert run.elapsed_seconds >= 0.1


def test_terminal_elapsed_includes_quality_gate_time(kit):
    _, bus, runs = kit

    class SlowEvaluator(_StubEvaluator):
        def evaluate(self, *, run_id, request, result):
            time.sleep(0.03)
            return super().evaluate(run_id=run_id, request=request, result=result)

    kernel = BauerKernel(runs=runs, bus=bus, evaluator=SlowEvaluator(True))
    out = kernel.execute(KernelRequest(task="x"), executor=_ok_executor)
    assert out.ok
    assert runs.get_run(out.run_id).elapsed_seconds >= 0.03


def test_failed_executor_retains_reported_usage(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus)

    def failed_executor(payload):
        return {"status": "failed", "error": "provider failed", "cost_estimate": 0.4,
                "tool_calls_count": 1, "usage_known": True, "llm_calls_count": 1,
                "elapsed_seconds": 0.2}

    out = kernel.execute(KernelRequest(task="x"), executor=failed_executor)
    assert out.status == "failed"
    run = runs.get_run(out.run_id)
    assert run.cost_estimate == 0.4
    assert run.tool_calls_count == 1
    assert run.usage_known is True
    assert run.llm_calls_count == 1
    assert run.elapsed_seconds >= 0.2


def test_evaluator_pass_completes(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus, evaluator=_StubEvaluator(True))
    out = kernel.execute(KernelRequest(task="x"), executor=_ok_executor)
    assert out.ok and "evaluating" in out.trajectory
    run = runs.get_run(out.run_id)
    assert run.validation_passed is True
    assert run.validation_results == [{"gate": "stub_gate", "passed": True, "reason": ""}]


# ─── Sprint 2: execução via adapter + operações de ciclo de vida ────────────


class _StubAdapter:
    """Adapter mínimo do contrato existente + healthcheck opcional."""

    name = "stub"

    def __init__(self):
        self.paused: list[str] = []
        self.stopped: list[str] = []

    def run_agent(self, request):
        return {"status": "completed", "output": f"adapter:{request.get('task', '')}",
                "run_id": request.get("run_id")}

    def stop_run(self, run_id):
        self.stopped.append(run_id)
        return {"status": "stopped", "run_id": run_id}

    def healthcheck(self):
        return {"status": "healthy", "runtime_adapter": self.name}


def test_execute_via_adapter_contract(kit):
    """Sem executor injetado, o Kernel resolve o adapter e chama run_agent."""
    _, bus, runs = kit
    adapter = _StubAdapter()
    kernel = BauerKernel(runs=runs, bus=bus,
                         adapter_factory=lambda name, config=None: adapter)
    out = kernel.execute(KernelRequest(task="oi", runtime_adapter="stub"))
    assert out.ok and out.output == "adapter:oi"
    assert runs.get_run(out.run_id).runtime_adapter == "stub"


def test_adapter_payload_carries_run_id(kit):
    _, bus, runs = kit
    seen: dict = {}

    class _Cap(_StubAdapter):
        def run_agent(self, request):
            seen.update(request)
            return {"status": "completed", "output": "x"}

    kernel = BauerKernel(runs=runs, bus=bus,
                         adapter_factory=lambda name, config=None: _Cap())
    out = kernel.execute(KernelRequest(task="t"))
    assert seen["run_id"] == out.run_id and seen["task"] == "t"


def test_pause_resume_cycle(kit):
    _, bus, runs = kit
    adapter = _StubAdapter()
    kernel = BauerKernel(runs=runs, bus=bus,
                         adapter_factory=lambda name, config=None: adapter)
    run = runs.create_run(session_id="s1", runtime_adapter="stub", status="queued")
    runs.start_run(run.id)

    paused = kernel.pause(run.id)
    assert paused["status"] == "paused"
    assert runs.get_run(run.id).status == "paused"
    # adapter sem pause_run → helper degrada p/ unsupported, sem quebrar
    assert paused["adapter"]["status"] == "unsupported"

    resumed = kernel.resume(run.id)
    assert resumed["status"] == "queued"
    assert runs.get_run(run.id).status == "queued"


def test_pause_illegal_state_raises(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus,
                         adapter_factory=lambda name, config=None: _StubAdapter())
    run = runs.create_run(session_id="s1", status="queued")  # não está running
    with pytest.raises(KernelStateError):
        kernel.pause(run.id)


def test_cancel_notifies_adapter(kit):
    _, bus, runs = kit
    adapter = _StubAdapter()
    kernel = BauerKernel(runs=runs, bus=bus,
                         adapter_factory=lambda name, config=None: adapter)
    run = runs.create_run(session_id="s1", runtime_adapter="stub", status="queued")
    result = kernel.cancel(run.id)
    assert result["status"] == "cancelled"
    assert adapter.stopped == [run.id]


def test_cancel_idempotent_on_terminal(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus,
                         adapter_factory=lambda name, config=None: _StubAdapter())
    run = runs.create_run(session_id="s1", status="queued")
    runs.start_run(run.id)
    runs.complete_run(run.id)
    result = kernel.cancel(run.id)
    assert result["status"] == "completed"  # terminal não muda


def test_healthcheck_via_kernel(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus,
                         adapter_factory=lambda name, config=None: _StubAdapter())
    assert kernel.healthcheck()["status"] == "healthy"


def test_healthcheck_helper_degrades_gracefully():
    from bauer.core.runtime.adapters.base import (
        adapter_healthcheck, adapter_pause, adapter_resume,
    )

    class _Bare:  # contrato antigo, sem os métodos opcionais
        name = "bare"

    assert adapter_healthcheck(_Bare())["status"] == "unknown"
    assert adapter_pause(_Bare(), "r1")["status"] == "unsupported"
    assert adapter_resume(_Bare(), "r1")["status"] == "unsupported"


def test_native_adapter_healthcheck():
    from bauer.core.runtime.adapters.bauer_native import BauerNativeRuntimeAdapter

    assert BauerNativeRuntimeAdapter().healthcheck()["status"] == "healthy"


# ─── Sprint 3: governança no ciclo de vida ───────────────────────────────────


class _KillSwitch:
    def __init__(self, enabled: bool):
        self._enabled = enabled

    def kill_switch_enabled(self) -> bool:
        return self._enabled


def test_kill_switch_cancels_before_any_work(kit):
    _, bus, runs = kit
    called = {"n": 0}

    def _exec(payload):
        called["n"] += 1
        return {"status": "completed"}

    kernel = BauerKernel(runs=runs, bus=bus, control=_KillSwitch(True))
    out = kernel.execute(KernelRequest(task="x"), executor=_exec)
    assert out.status == "cancelled" and called["n"] == 0
    assert "kill switch" in (out.error or "")
    assert runs.get_run(out.run_id).status == "cancelled"


def test_kill_switch_off_executes_normally(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus, control=_KillSwitch(False))
    out = kernel.execute(KernelRequest(task="x"), executor=_ok_executor)
    assert out.ok


def test_ask_creates_real_approval_and_approve_continues(kit, tmp_path):
    from bauer.core.policy.approvals import ApprovalManager

    _, bus, runs = kit
    approvals = ApprovalManager(root=tmp_path / "runtime", event_bus=bus)
    kernel = BauerKernel(runs=runs, bus=bus, policy=_StubPolicy("ask", "operação sensível"),
                         approvals=approvals)
    out = kernel.execute(KernelRequest(task="deploy"), executor=_ok_executor)
    assert out.status == "waiting_approval" and out.approval_id

    record = approvals.get(out.approval_id)
    assert record is not None and record.status == "pending"
    assert record.run_id == out.run_id

    # aprovação humana → run continua até o fim pelo MESMO trilho
    final = kernel.approve(out.approval_id, executor=_ok_executor)
    assert final.ok and final.run_id == out.run_id
    assert approvals.get(out.approval_id).status == "approved"
    assert runs.get_run(out.run_id).status == "completed"


def test_deny_fails_the_waiting_run(kit, tmp_path):
    from bauer.core.policy.approvals import ApprovalManager

    _, bus, runs = kit
    approvals = ApprovalManager(root=tmp_path / "runtime", event_bus=bus)
    kernel = BauerKernel(runs=runs, bus=bus, policy=_StubPolicy("ask"),
                         approvals=approvals)
    out = kernel.execute(KernelRequest(task="deploy"), executor=_ok_executor)
    result = kernel.deny(out.approval_id)
    assert result["status"] == "denied"
    run = runs.get_run(out.run_id)
    assert run.status == "failed" and "negada" in (run.error or "")


def test_cost_recorded_in_budget_on_completion(kit):
    _, bus, runs = kit
    recorded: list[dict] = []

    class _Budget:
        def record_run_cost(self, **kw):
            recorded.append(kw)

    kernel = BauerKernel(runs=runs, bus=bus, budget=_Budget())
    out = kernel.execute(
        KernelRequest(task="x", agent_id="a9"),
        executor=lambda p: {"status": "completed", "output": "ok", "cost_estimate": 0.042},
    )
    assert out.ok
    assert recorded and recorded[0]["cost_usd"] == 0.042
    assert recorded[0]["run_id"] == out.run_id
    assert runs.get_run(out.run_id).cost_estimate == 0.042


def test_non_serializable_input_does_not_crash_persistence(kit):
    """client (objeto vivo) no input não pode quebrar o JsonlStateStore."""
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus)
    seen: dict = {}

    class _FakeClient:
        pass

    def _exec(payload):
        seen.update(payload)
        return {"status": "completed", "output": "ok"}

    client = _FakeClient()
    out = kernel.execute(KernelRequest(task="x", input={"client": client, "model": "m1"}),
                         executor=_exec)
    assert out.ok
    # o executor recebeu o objeto VIVO...
    assert seen["client"] is client and seen["model"] == "m1"
    # ...mas o persistido foi saneado (marcador em vez do objeto)
    stored = runs.get_run(out.run_id).input
    assert stored["model"] == "m1"
    assert "non-serializable" in str(stored["client"])


def test_build_kernel_composes_governance(tmp_path):
    """build_kernel liga control/approvals/budget por padrão (produção)."""
    from bauer.core.kernel import build_kernel

    kernel = build_kernel(None, root=str(tmp_path / "runtime"),
                          workspace=str(tmp_path / "ws"))
    assert kernel.control is not None
    assert kernel.approvals is not None
    assert kernel.budget is not None
    assert kernel.policy is not None


# ─── Sprint 4: resiliência in-loop ───────────────────────────────────────────


def test_retry_succeeds_on_second_attempt(kit):
    _, bus, runs = kit
    calls = {"n": 0}

    def _flaky(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("falha transitória")
        return {"status": "completed", "output": "ok"}

    kernel = BauerKernel(runs=runs, bus=bus)
    out = kernel.execute(KernelRequest(task="x", max_retries=2), executor=_flaky)
    assert out.ok and calls["n"] == 2
    # trajetória mostra o ciclo retrying → queued → running
    assert "retrying" in out.trajectory
    assert out.trajectory.count("running") == 2


def test_retry_exhausted_fails(kit):
    _, bus, runs = kit
    calls = {"n": 0}

    def _always_fails(payload):
        calls["n"] += 1
        raise RuntimeError("permanente")

    kernel = BauerKernel(runs=runs, bus=bus)
    out = kernel.execute(KernelRequest(task="x", max_retries=2), executor=_always_fails)
    assert out.status == "failed" and calls["n"] == 3  # 1 + 2 retries
    assert out.trajectory.count("retrying") == 2


def test_no_retry_by_default(kit):
    _, bus, runs = kit
    calls = {"n": 0}

    def _fails(payload):
        calls["n"] += 1
        raise RuntimeError("x")

    kernel = BauerKernel(runs=runs, bus=bus)
    out = kernel.execute(KernelRequest(task="x"), executor=_fails)
    assert out.status == "failed" and calls["n"] == 1
    assert "retrying" not in out.trajectory


def test_fallback_adapter_takes_over(kit):
    _, bus, runs = kit

    class _Broken(_StubAdapter):
        name = "broken"

        def run_agent(self, request):
            raise RuntimeError("adapter primário caiu")

    good = _StubAdapter()
    good.name = "good"
    adapters = {"broken": _Broken(), "good": good}

    kernel = BauerKernel(
        runs=runs, bus=bus,
        adapter_factory=lambda name, config=None: adapters[name or "broken"],
    )
    out = kernel.execute(KernelRequest(task="oi", runtime_adapter="broken",
                                       fallback_adapters=["good"]))
    assert out.ok and out.output == "adapter:oi"
    # o run reflete o adapter que efetivamente executou
    assert runs.get_run(out.run_id).runtime_adapter == "good"
    # evento de fallback auditável
    msgs = [e.message for e in bus.list_events(run_id=out.run_id) if e.message]
    assert any("fallback" in m for m in msgs)


def test_unresolvable_fallback_skipped_to_next(kit):
    _, bus, runs = kit
    good = _StubAdapter()
    good.name = "good"

    def _factory(name, config=None):
        if name == "good":
            return good
        raise RuntimeError(f"adapter {name} não registrado")

    def _fails(payload):
        raise RuntimeError("primário caiu")

    kernel = BauerKernel(runs=runs, bus=bus, adapter_factory=_factory)
    out = kernel.execute(
        KernelRequest(task="oi", fallback_adapters=["fantasma", "good"]),
        executor=_fails,
    )
    assert out.ok and out.output == "adapter:oi"


def test_recover_marks_stuck_runs_failed(kit):
    from datetime import UTC, datetime, timedelta

    _, bus, runs = kit
    # run preso em running com updated_at antigo (simula crash)
    run = runs.create_run(session_id="s1", status="queued")
    runs.start_run(run.id)
    old = (datetime.now(UTC) - timedelta(seconds=3600)).isoformat()
    data = runs.get_run(run.id).__dict__ | {"updated_at": old}
    runs.store.upsert("runs", data)

    kernel = BauerKernel(runs=runs, bus=bus,
                         adapter_factory=lambda name, config=None: _StubAdapter())
    recovered = kernel.recover(max_age_s=900)
    assert any(r["run_id"] == run.id for r in recovered)
    assert runs.get_run(run.id).status == "failed"
    # run recente NÃO é tocado
    fresh = runs.create_run(session_id="s2", status="queued")
    runs.start_run(fresh.id)
    assert kernel.recover(max_age_s=900) == []
    assert runs.get_run(fresh.id).status == "running"


# ─── Sprint 5: Evaluator + quality gates + replan ────────────────────────────


def test_default_gates_pass_good_output():
    from bauer.agno_runtime.evaluator import Evaluator

    v = Evaluator().evaluate(run_id="r", request=None,
                             result={"output": "resultado útil"})
    assert v.passed and len(v.gates) == 2


def test_empty_output_reproved():
    from bauer.agno_runtime.evaluator import Evaluator

    v = Evaluator().evaluate(run_id="r", request=None, result={"output": "  "})
    assert not v.passed and "non_empty_output" in v.reason


def test_traceback_in_output_reproved():
    """O gate reprova output que É um stacktrace — não output que CONTÉM um.

    Contrato ESTREITADO de propósito (ver tests/test_gate_traceback_falso_positivo.py).
    A versão anterior deste teste exigia reprovar "fiz tudo!\\nTraceback...", e
    ela tinha razão: é falso sucesso. O problema é que a regra que pega esse
    caso ("contém traceback") também reprova o oposto semântico — o agente
    MOSTRANDO ao usuário o erro que acabou de diagnosticar. Prosa seguida de
    traceback descreve os dois casos; nenhum farejador de texto os separa.

    Escolha: preferimos deixar passar um falso sucesso a reprovar toda sessão de
    depuração. Um é raro e tem rede embaixo (o gate de testes do S11, que checa
    execução em vez de texto); o outro é diário e derruba o run depois de gastar
    o orçamento de replan.

    CUSTO ACEITO: até o gate de testes existir, "fiz tudo!" + traceback passa.
    """
    from bauer.agno_runtime.evaluator import Evaluator

    v = Evaluator().evaluate(run_id="r", request=None, result={
        "output": "Traceback (most recent call last):\n  File ..."
    })
    assert not v.passed and "no_traceback" in v.reason

    # o caso que o contrato novo deixa passar, explicitado para não voltar
    # como surpresa
    v2 = Evaluator().evaluate(run_id="r", request=None, result={
        "output": "fiz tudo!\nTraceback (most recent call last):\n  File ..."
    })
    assert v2.passed, "prosa + traceback passa; quem pega isso é o gate de testes (S11)"


def test_callable_gate_with_reason():
    from bauer.agno_runtime.evaluator import CallableGate, Evaluator

    gate = CallableGate("tem_oi", lambda req, res: "" if "oi" in str(res.get("output"))
                        else "faltou 'oi' no output")
    ev = Evaluator([gate])
    assert ev.evaluate(run_id="r", request=None, result={"output": "oi!"}).passed
    v = ev.evaluate(run_id="r", request=None, result={"output": "tchau"})
    assert not v.passed and "faltou 'oi'" in v.reason


def test_broken_gate_does_not_reprove():
    from bauer.agno_runtime.evaluator import CallableGate, Evaluator

    def _boom(req, res):
        raise RuntimeError("gate bugado")

    v = Evaluator([CallableGate("bugado", _boom)]).evaluate(
        run_id="r", request=None, result={"output": "x"})
    assert v.passed  # gate quebrado é problema do gate, não do resultado


def test_broken_critical_gate_blocks_completion():
    from bauer.agno_runtime.evaluator import Evaluator

    class CriticalBrokenGate:
        name = "critical_broken"
        critical = True

        def check(self, *, request, result):
            raise RuntimeError("infra indisponível")

    v = Evaluator([CriticalBrokenGate()]).evaluate(
        run_id="r", request=None, result={"output": "ok"}
    )
    assert not v.passed
    assert "bloqueante" in v.reason


def test_replan_fixes_on_second_execution(kit):
    """Gate reprova a 1ª execução → replan re-executa com feedback → passa."""
    from bauer.agno_runtime.evaluator import Evaluator

    _, bus, runs = kit
    calls: list[dict] = []

    def _exec(payload):
        calls.append(dict(payload))
        if payload.get("replan_attempt"):
            return {"status": "completed", "output": "agora sim, corrigido"}
        return {"status": "completed", "output": ""}  # 1ª volta: output vazio

    kernel = BauerKernel(runs=runs, bus=bus, evaluator=Evaluator(max_replans=1))
    out = kernel.execute(KernelRequest(task="x"), executor=_exec)
    assert out.ok and out.output == "agora sim, corrigido"
    assert len(calls) == 2
    # a 2ª execução recebeu o motivo da reprovação
    assert "output vazio" in calls[1]["replan_feedback"]
    # trajetória: ... running → evaluating → planning → ... → running → evaluating → completed
    assert out.trajectory.count("evaluating") == 2
    assert out.trajectory.count("planning") == 2  # 1 inicial + 1 replan


def test_replan_budget_exhausted_fails(kit):
    """Orçamento de replan esgotado reprova — com o executor MUDANDO a cada
    passada.

    Antes este teste usava um executor que devolvia sempre a mesma saída vazia e
    afirmava `calls == 3` (1 + 2 replans). Isso passou a medir desperdício: o
    sinal "plano sem mudança entre replans" (§13) agora corta no primeiro replan
    estéril, porque gastar outro orçamento inteiro para receber byte a byte a
    mesma coisa é o pior negócio que o Kernel pode fazer. O caso do executor
    parado tem teste próprio em `test_sinais_de_progresso.py`; aqui o que
    importa é o fim do ORÇAMENTO.
    """
    from bauer.agno_runtime.evaluator import Evaluator

    _, bus, runs = kit
    calls = {"n": 0}

    def _sempre_ruim(payload):
        calls["n"] += 1
        # muda a cada passada (senão o corte por replan estéril entra antes),
        # mas nunca fica boa — o gate de saída não-vazia continua reprovando
        return {"status": "completed", "output": "   " * calls["n"]}

    kernel = BauerKernel(runs=runs, bus=bus, evaluator=Evaluator(max_replans=2))
    out = kernel.execute(KernelRequest(task="x"), executor=_sempre_ruim)
    assert out.status == "failed" and "quality gate" in (out.error or "")
    assert calls["n"] == 3  # 1 + 2 replans


def test_build_kernel_wires_evaluator_from_config(tmp_path):
    from bauer.config_loader import BauerConfig, KernelSection, ModelSection
    from bauer.core.kernel import build_kernel

    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"),
                      kernel=KernelSection(evaluator_enabled=True, max_replans=3))
    kernel = build_kernel(cfg, root=str(tmp_path / "rt"), workspace=str(tmp_path / "ws"))
    assert kernel.evaluator is not None and kernel.evaluator.max_replans == 3

    # Default LIGADO: sem gates, "o agente nao pode declarar sucesso sem
    # validacao" (criterio 4) seria aspiracao. Desligar exige dizer.
    cfg_default = BauerConfig(model=ModelSection(provider="ollama", name="x"))
    kernel_default = build_kernel(cfg_default, root=str(tmp_path / "rt2"),
                                  workspace=str(tmp_path / "ws"))
    assert kernel_default.evaluator is not None

    cfg_off = BauerConfig(model=ModelSection(provider="ollama", name="x"),
                          kernel=KernelSection(evaluator_enabled=False))
    kernel_off = build_kernel(cfg_off, root=str(tmp_path / "rt3"),
                              workspace=str(tmp_path / "ws"))
    assert kernel_off.evaluator is None


# ─── Sprint 6a: kernel.stream() (generator) ──────────────────────────────────


def _consume_stream(gen):
    """Recolhe (deltas concatenados, evento final KernelRun) de kernel.stream()."""
    deltas = []
    final = None
    for evt in gen:
        if evt["event"] == "message.delta":
            deltas.append(evt["content"])
        elif evt["event"] == "final":
            final = evt["run"]
    return "".join(deltas), final


def _stream_ok_executor(payload):
    yield {"event": "message.delta", "content": "olá"}
    yield {"event": "message.delta", "content": ", mundo"}
    yield {"event": "run.completed", "status": "completed", "tool_calls_count": 2}


def test_stream_happy_path_forwards_deltas_and_final(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus)
    text, final = _consume_stream(kernel.stream(KernelRequest(task="oi"),
                                                executor=_stream_ok_executor))
    assert text == "olá, mundo"
    assert final.ok and final.output == "olá, mundo"
    assert final.trajectory == ["created", "planning", "policy_check", "queued", "running", "completed"]
    assert runs.get_run(final.run_id).status == "completed"
    assert runs.get_run(final.run_id).tool_calls_count == 2


def test_stream_forwards_deltas_before_failure(kit):
    """Deltas já emitidos permanecem no stream mesmo se o run falhar depois —
    o caller (SSE) já os mostrou; não há como 'desmostrar'."""
    _, bus, runs = kit

    def _flaky_stream(payload):
        yield {"event": "message.delta", "content": "parcial"}
        yield {"event": "run.failed", "error": "conexão caiu no meio"}

    kernel = BauerKernel(runs=runs, bus=bus)
    text, final = _consume_stream(kernel.stream(KernelRequest(task="x"),
                                                executor=_flaky_stream))
    assert text == "parcial"
    assert final.status == "failed" and "conexão caiu" in (final.error or "")
    assert final.output == "parcial"  # o que já foi mostrado


def test_stream_executor_exception_fails_run(kit):
    _, bus, runs = kit

    def _boom(payload):
        raise RuntimeError("provider indisponível")
        yield  # torna a função um generator (nunca alcançado)

    kernel = BauerKernel(runs=runs, bus=bus)
    _, final = _consume_stream(kernel.stream(KernelRequest(task="x"), executor=_boom))
    assert final.status == "failed" and "indisponível" in (final.error or "")


def test_stream_policy_deny_never_touches_executor(kit):
    _, bus, runs = kit
    called = {"n": 0}

    def _exec(payload):
        called["n"] += 1
        yield {"event": "message.delta", "content": "x"}

    kernel = BauerKernel(runs=runs, bus=bus, policy=_StubPolicy("deny", "bloqueado"))
    _, final = _consume_stream(kernel.stream(KernelRequest(task="x"), executor=_exec))
    assert final.status == "failed" and final.policy_action == "deny"
    assert called["n"] == 0


def test_stream_policy_ask_parks_before_executor(kit):
    _, bus, runs = kit
    called = {"n": 0}

    def _exec(payload):
        called["n"] += 1
        yield {"event": "message.delta", "content": "x"}

    kernel = BauerKernel(runs=runs, bus=bus, policy=_StubPolicy("ask"))
    _, final = _consume_stream(kernel.stream(KernelRequest(task="x"), executor=_exec))
    assert final.status == "waiting_approval" and called["n"] == 0


def test_stream_kill_switch_cancels_before_executor(kit):
    _, bus, runs = kit
    called = {"n": 0}

    def _exec(payload):
        called["n"] += 1
        yield {"event": "message.delta", "content": "x"}

    kernel = BauerKernel(runs=runs, bus=bus, control=_KillSwitch(True))
    _, final = _consume_stream(kernel.stream(KernelRequest(task="x"), executor=_exec))
    assert final.status == "cancelled" and called["n"] == 0


def test_stream_evaluator_gate_blocks_completion(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus, evaluator=_StubEvaluator(False))
    text, final = _consume_stream(kernel.stream(KernelRequest(task="x"),
                                                executor=_stream_ok_executor))
    assert text == "olá, mundo"  # já emitido
    assert final.status == "failed" and "quality gate" in (final.error or "")
    assert "evaluating" in final.trajectory


def test_stream_forwards_intermediate_events_passthrough(kit):
    """6c: eventos intermediários (tool/fase/rota) atravessam o kernel.stream()
    para o front-end SSE — sem isso a narração de fases sumiria na migração."""
    _, bus, runs = kit

    def _stream(payload):
        yield {"event": "route", "tier": "fast", "model": "m1"}
        yield {"event": "message.delta", "content": "olá"}
        yield {"event": "tool", "name": "read_file", "label": "Lendo arquivo"}
        yield {"event": "message.delta", "content": " mundo"}
        yield {"event": "run.completed", "tool_calls_count": 1}

    kernel = BauerKernel(runs=runs, bus=bus)
    events = list(kernel.stream(KernelRequest(task="x"), executor=_stream))
    kinds = [e["event"] for e in events]
    assert kinds == ["route", "message.delta", "tool", "message.delta", "final"]
    # o tool event chegou intacto (kernel não opina no formato)
    tool = next(e for e in events if e["event"] == "tool")
    assert tool["name"] == "read_file" and tool["label"] == "Lendo arquivo"
    # run.completed NÃO foi re-emitido (o "final" já sinaliza o fim), mas seus
    # metadados foram absorvidos
    final = events[-1]["run"]
    assert final.ok and final.output == "olá mundo"
    assert runs.get_run(final.run_id).tool_calls_count == 1


def test_stream_persists_agent_activity_without_breaking_sse(kit):
    _, bus, runs = kit

    def _stream(_payload):
        yield {
            "event": "agent.started",
            "status": "running",
            "agent_id": "bauer.research",
            "data": {"team_id": "bauer.software_team", "agno_event": "RunStarted"},
        }
        yield {"event": "agent.message.sent", "status": "working", "agent_id": "bauer.research"}
        yield {"event": "message.delta", "content": "feito"}
        yield {"event": "agent.completed", "status": "completed", "agent_id": "bauer.research"}
        yield {"event": "run.completed"}

    kernel = BauerKernel(runs=runs, bus=bus)
    events = list(kernel.stream(KernelRequest(task="pesquise"), executor=_stream))
    assert [event["event"] for event in events] == [
        "agent.started", "agent.message.sent", "message.delta", "agent.completed", "final",
    ]
    persisted = bus.list_events(run_id=events[-1]["run"].run_id)
    assert [event.event_type for event in persisted if event.event_type.startswith("agent.")] == [
        "agent.started", "agent.message.sent", "agent.completed",
    ]
    started = next(event for event in persisted if event.event_type == "agent.started")
    assert started.agent_id == "bauer.research"
    assert started.data["team_id"] == "bauer.software_team"


def test_stream_client_disconnect_cancels_run(kit):
    """Regressão: desconexão do caller no meio do stream (GeneratorExit)
    deixava o run preso em `running` até o recover() — agora cancela na hora."""
    _, bus, runs = kit

    def _stream(payload):
        yield {"event": "message.delta", "content": "a"}
        yield {"event": "message.delta", "content": "b"}
        yield {"event": "run.completed"}

    kernel = BauerKernel(runs=runs, bus=bus)
    gen = kernel.stream(KernelRequest(task="x"), executor=_stream)
    first = next(gen)
    assert first["event"] == "message.delta"

    gen.close()  # simula o cliente SSE desconectando

    run = runs.list_runs()[0]
    assert run.status == "cancelled"
    assert "interrompido" in (run.error or "")


def test_stream_via_real_adapter_contract(kit):
    """Sem executor injetado, usa adapter.stream_agent() (contrato existente)."""
    _, bus, runs = kit

    class _StreamAdapter:
        name = "stream-stub"

        def stream_agent(self, request):
            yield {"event": "message.delta", "content": f"eco:{request.get('task', '')}"}
            yield {"event": "run.completed"}

    kernel = BauerKernel(runs=runs, bus=bus,
                         adapter_factory=lambda name, config=None: _StreamAdapter())
    text, final = _consume_stream(kernel.stream(KernelRequest(task="oi")))
    assert text == "eco:oi" and final.ok


# ─── Sprint 6c: admit() — admissão sem custódia ──────────────────────────────


def _no_adapter_factory(name, config=None):
    raise AssertionError("admit() não deve resolver adapter")


def test_admit_allow_leaves_run_queued(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus, adapter_factory=_no_adapter_factory)
    run, early = kernel.admit(KernelRequest(task="oi", agent_id="a1"))
    assert early is None
    persisted = runs.get_run(run.id)
    assert persisted.status == "queued"
    # trajetória completa persistida ANTES da execução (que fica com o caller)
    statuses = [r["status"] for r in runs.store.list("runs") if r["id"] == run.id]
    assert statuses == ["created", "planning", "policy_check", "queued"]


def test_admit_kill_switch_returns_cancelled(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus, control=_KillSwitch(True),
                         adapter_factory=_no_adapter_factory)
    run, early = kernel.admit(KernelRequest(task="oi"))
    assert early is not None and early.status == "cancelled"
    assert runs.get_run(run.id).status == "cancelled"


def test_admit_policy_deny_returns_failed(kit):
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus, policy=_StubPolicy("deny", "sem verba"),
                         adapter_factory=_no_adapter_factory)
    _, early = kernel.admit(KernelRequest(task="oi"))
    assert early is not None and early.status == "failed"
    assert early.policy_action == "deny" and "sem verba" in (early.error or "")


def test_admit_policy_ask_returns_waiting_with_approval(kit, tmp_path):
    from bauer.core.policy.approvals import ApprovalManager

    _, bus, runs = kit
    approvals = ApprovalManager(root=tmp_path / "runtime", event_bus=bus)
    kernel = BauerKernel(runs=runs, bus=bus, policy=_StubPolicy("ask"),
                         approvals=approvals, adapter_factory=_no_adapter_factory)
    _, early = kernel.admit(KernelRequest(task="deploy"))
    assert early is not None and early.status == "waiting_approval"
    assert early.approval_id and approvals.get(early.approval_id).status == "pending"


def test_admitted_run_completes_by_caller(kit):
    """O caller assume após a admissão: start_run → complete_run, como o
    /stream faz — a máquina de estados permite (queued→running→completed)."""
    _, bus, runs = kit
    kernel = BauerKernel(runs=runs, bus=bus, adapter_factory=_no_adapter_factory)
    run, early = kernel.admit(KernelRequest(task="oi"))
    assert early is None
    runs.start_run(run.id)
    runs.complete_run(run.id, output={"response": "ok"}, tool_calls_count=2)
    final = runs.get_run(run.id)
    assert final.status == "completed" and final.tool_calls_count == 2


# ─── flag de config ──────────────────────────────────────────────────────────


def test_kernel_ligado_por_default():
    """HARNESS-020: config sem seção `kernel:` HERDA governança.

    Era opt-in enquanto 9 caminhos não passavam pelo Kernel — ligar a flag
    naquele estado a faria mentir. Depois do S8 todos passam, e o default virou
    por um motivo concreto: `load_config` NÃO mescla o config do diretório com o
    de $BAUER_HOME. Com default False, qualquer projeto com config.yaml próprio
    e sem a seção desligava a governança inteira sem ninguém notar — medido,
    `bauer agent run-one` numa pasta assim não criava Run nenhum.
    """
    from bauer.config_loader import BauerConfig, ModelSection

    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"))
    assert kernel_enabled(cfg) is True


def test_kernel_pode_ser_desligado_explicitamente():
    """Desligar continua possível — mas agora exige dizer isso."""
    from bauer.config_loader import BauerConfig, KernelSection, ModelSection

    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"),
                      kernel=KernelSection(enabled=False))
    assert kernel_enabled(cfg) is False


def test_kernel_flag_opt_in():
    from bauer.config_loader import BauerConfig, KernelSection, ModelSection

    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"),
                      kernel=KernelSection(enabled=True))
    assert kernel_enabled(cfg) is True


def test_kernel_enabled_tolerates_garbage():
    assert kernel_enabled(None) is False
    assert kernel_enabled(object()) is False


@pytest.mark.parametrize(
    ("operation", "input_data", "metadata", "expected"),
    [
        ("network.http", {"contains_secret": True}, {"contains_secret": False}, "deny"),
        ("filesystem.write", {"path": "../outside.txt"}, {"path": "inside.txt"}, "ask"),
    ],
)
def test_kernel_policy_uses_input_risk_facts_before_metadata(
    kit, tmp_path, operation, input_data, metadata, expected,
):
    """Risk is supplied by the request input; metadata cannot downgrade it."""
    _, bus, runs = kit
    from bauer.core.policy import PolicyEngine

    kernel = BauerKernel(
        runs=runs, bus=bus, policy=PolicyEngine(workspace=tmp_path, runtime_root=tmp_path / "runtime"),
    )
    out = kernel.execute(KernelRequest(
        task="x", agent_id="trusted-agent", operation=operation,
        input={**input_data, "agent_id": "untrusted-input"},
        metadata={**metadata, "agent_id": "untrusted-metadata"},
    ), executor=_ok_executor)
    assert out.policy_action == expected
    assert runs.get_run(out.run_id).agent_id == "trusted-agent"
