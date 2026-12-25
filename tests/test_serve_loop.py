"""Modo autônomo no serve (/loop da UI web) — motor de rodadas + endpoints.

Motor (bauer/serve_loop.py): mesma semântica de conclusão da CLI — rodada
só-texto é candidata a "terminei", nudge de confirmação, segunda só-texto
confirma. Endpoints: POST /loop (background, governado), GET /loop/{id},
POST /loop/{id}/stop, GET /loops.
"""

from __future__ import annotations

import textwrap
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bauer.autonomous_budget import AutonomousBudget
from bauer.serve_loop import LOOP_CONFIRM_NUDGE, run_loop_rounds
from tests._deadlines import ANTI_HANG  # noqa: E402

pytestmark = pytest.mark.usefixtures("modelo_do_cliente")


class _Ctx:
    def __init__(self):
        self.messages: list[dict] = []

    def add_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})


def _budget(**kw):
    return AutonomousBudget(max_cost_usd=kw.get("cost", 10.0),
                            max_wall_seconds=kw.get("secs", 300),
                            max_tool_calls=kw.get("tools", 100))


# ─── motor de rodadas (puro) ─────────────────────────────────────────────────


def test_two_textonly_rounds_complete():
    """Rodada só-texto → nudge → segunda só-texto → completed (regra da CLI)."""
    ctx = _Ctx()
    turns = iter([("terminei a tarefa", []), ("confirmo: completa", [])])
    stop, rounds, last, tools = run_loop_rounds(
        goal="faça X", ctx=ctx, turn_fn=lambda: next(turns), budget=_budget())
    assert stop == "completed" and rounds == 2
    assert last == "confirmo: completa" and tools == []
    # o nudge foi injetado entre as rodadas
    assert any(LOOP_CONFIRM_NUDGE in m["content"] for m in ctx.messages)


def test_tool_round_resets_completion_candidate():
    """texto → nudge → rodada COM tools (ainda trabalhando) → texto → nudge →
    texto → completed. Só duas só-texto CONSECUTIVAS encerram."""
    ctx = _Ctx()
    turns = iter([
        ("vou começar", []),
        ("criei o arquivo", [{"tool": "write_file"}]),
        ("pronto", []),
        ("confirmo", []),
    ])
    stop, rounds, _, tools = run_loop_rounds(
        goal="faça X", ctx=ctx, turn_fn=lambda: next(turns), budget=_budget())
    assert stop == "completed" and rounds == 4 and len(tools) == 1


def test_budget_tool_calls_stops_loop():
    ctx = _Ctx()

    def _busy():
        return "trabalhando", [{"tool": "t"}] * 5

    stop, rounds, _, _ = run_loop_rounds(
        goal="x", ctx=ctx, turn_fn=_busy, budget=_budget(tools=8))
    assert stop == "budget_exhausted"
    assert rounds == 2  # 5 tools + 5 tools > 8 → o topo da 3ª rodada corta


def test_preaccounted_tool_log_is_not_counted_twice():
    ctx = _Ctx()
    turns = iter([("working", [{"tool": "t", "budget_accounted": True}] * 50)])
    stop, rounds, _, _ = run_loop_rounds(
        goal="x", ctx=ctx, turn_fn=lambda: next(turns), budget=_budget(tools=50), max_rounds=1,
    )
    assert stop == "max_rounds" and rounds == 1


def test_tool_batch_never_dispatches_past_hard_budget():
    """60 proposed actions under cap 50: the 51st must not reach the router."""
    from bauer.agent import run_one_turn

    class _TurnCtx:
        def __init__(self):
            self.messages = []

        def get_payload(self):
            return self.messages

        def add_assistant(self, text):
            self.messages.append({"role": "assistant", "content": text})

        def add_user(self, text):
            self.messages.append({"role": "user", "content": text})

    class _Client:
        def chat_stream(self, *_args, **_kwargs):
            return iter(["\n".join(
                f'{{"action":"t","args":{{"n":{number}}}}}' for number in range(60)
            )])

    class _Router:
        def __init__(self):
            self.calls = 0

        def available_tools(self):
            return ["t"]

        def execute(self, _action):
            self.calls += 1
            return "ok"

    router = _Router()
    budget = _budget(tools=50)
    response, log = run_one_turn(_TurnCtx(), router, _Client(), "m", budget=budget)
    assert "Limite de ferramentas" in response
    assert router.calls == len(log) == 50
    assert budget.remaining_tool_calls() == 0


def test_should_stop_interrupts_between_rounds():
    ctx = _Ctx()
    calls = {"n": 0}

    def _turn():
        calls["n"] += 1
        return "trabalhando", [{"tool": "t"}]

    def _stop():
        return "kill_switch" if calls["n"] >= 2 else None

    stop, rounds, _, _ = run_loop_rounds(
        goal="x", ctx=ctx, turn_fn=_turn, budget=_budget(), should_stop=_stop)
    assert stop == "kill_switch" and rounds == 2  # parou ANTES da 3ª rodada


@pytest.fixture
def no_retry_wait(monkeypatch):
    import bauer.serve_loop as serve_loop

    waits: list[float] = []
    monkeypatch.setattr(serve_loop, "_sleep", waits.append)
    monkeypatch.setattr(serve_loop.time, "monotonic", _fake_clock(waits))
    return waits


def _fake_clock(waits):
    def now():
        return sum(waits)
    return now


def test_turn_exception_stops_as_provider_error(no_retry_wait):
    ctx = _Ctx()
    calls = []

    def _boom():
        calls.append(1)
        raise RuntimeError("429 rate limited")

    stop, rounds, last, _ = run_loop_rounds(
        goal="x", ctx=ctx, turn_fn=_boom, budget=_budget())
    assert stop == "provider_error" and "429" in last
    assert len(calls) == 4  # 1 + 3 tentativas para erro transitório
    assert rounds == 1


def test_transient_provider_error_is_retried_and_the_loop_continues(no_retry_wait):
    """Sprint 78: na Beelink um /loop morreu em 2 s na 1ª rodada por um erro
    passageiro; repetido logo depois, rodou sem erro."""
    ctx = _Ctx()
    outcomes = iter([RuntimeError("503 Service Unavailable"), ("feito", []), ("confirmo", [])])

    def _turn():
        item = next(outcomes)
        if isinstance(item, Exception):
            raise item
        return item

    stop, rounds, last, _ = run_loop_rounds(goal="x", ctx=ctx, turn_fn=_turn, budget=_budget())
    assert stop == "completed" and rounds == 2 and last == "confirmo"
    assert sum(no_retry_wait) == pytest.approx(5.0)


def test_permanent_provider_error_is_not_retried(no_retry_wait):
    ctx = _Ctx()
    calls = []

    def _turn():
        calls.append(1)
        raise RuntimeError("401 Unauthorized: invalid api key")

    stop, _, last, _ = run_loop_rounds(goal="x", ctx=ctx, turn_fn=_turn, budget=_budget())
    assert stop == "provider_error" and len(calls) == 1
    assert "RuntimeError" in last and "401" in last
    assert no_retry_wait == []


def test_stop_during_retry_wait_ends_the_loop(no_retry_wait):
    ctx = _Ctx()

    def _turn():
        raise RuntimeError("503 Service Unavailable")

    def _should_stop():
        return "cancelled" if no_retry_wait else None

    stop, _, _, _ = run_loop_rounds(
        goal="x", ctx=ctx, turn_fn=_turn, budget=_budget(), should_stop=_should_stop)
    assert stop == "cancelled"


def test_empty_response_stops():
    ctx = _Ctx()
    stop, _, _, _ = run_loop_rounds(
        goal="x", ctx=ctx, turn_fn=lambda: ("", []), budget=_budget())
    assert stop == "empty_response"


def test_max_rounds_hard_cap():
    ctx = _Ctx()
    stop, rounds, _, _ = run_loop_rounds(
        goal="x", ctx=ctx, turn_fn=lambda: ("vai", [{"tool": "t"}]),
        budget=_budget(tools=10_000), max_rounds=3)
    assert stop == "max_rounds" and rounds == 3


def test_on_round_receives_each_round():
    ctx = _Ctx()
    seen: list[int] = []
    turns = iter([("a", [{"tool": "t"}]), ("fim", []), ("confirmo", [])])
    run_loop_rounds(goal="x", ctx=ctx, turn_fn=lambda: next(turns),
                    budget=_budget(), on_round=lambda n, t, tl: seen.append(n))
    assert seen == [1, 2, 3]


# ─── resolve_loop_limits (helper unificado) ──────────────────────────────────


class _LoopSec:
    def __init__(self, minutes=30, tools=120, cost=2.0, approval="threshold"):
        self.max_minutes = minutes
        self.max_tool_calls = tools
        self.max_cost_usd = cost
        self.approval_mode = approval


def test_limits_no_overrides_uses_config():
    from bauer.serve_loop import resolve_loop_limits
    r = resolve_loop_limits(_LoopSec(), {}, clamp_to_config=False)
    assert (r.max_minutes, r.max_tool_calls, r.max_cost_usd) == (30, 120, 2.0)
    assert r.approval_mode == "threshold"


def test_limits_cli_override_replaces():
    """CLI (clamp=False): override maior que o config VENCE."""
    from bauer.serve_loop import resolve_loop_limits
    r = resolve_loop_limits(_LoopSec(tools=120), {"max_tool_calls": 500},
                            clamp_to_config=False)
    assert r.max_tool_calls == 500


def test_limits_http_override_only_tightens():
    """HTTP (clamp=True): override maior que o config é CORTADO no teto."""
    from bauer.serve_loop import resolve_loop_limits
    r = resolve_loop_limits(_LoopSec(tools=120, minutes=30, cost=2.0),
                            {"max_tool_calls": 500, "max_minutes": 5, "max_cost_usd": 99.0},
                            clamp_to_config=True)
    assert r.max_tool_calls == 120  # 500 > teto → teto
    assert r.max_minutes == 5       # 5 < teto → aceita
    assert r.max_cost_usd == 2.0    # 99 > teto → teto


def test_limits_none_overrides_inherit():
    from bauer.serve_loop import resolve_loop_limits
    r = resolve_loop_limits(_LoopSec(minutes=45),
                            {"max_minutes": None, "max_tool_calls": None},
                            clamp_to_config=True)
    assert r.max_minutes == 45


def test_limits_reject_invalid():
    from bauer.serve_loop import resolve_loop_limits
    with pytest.raises(ValueError):
        resolve_loop_limits(_LoopSec(), {"max_minutes": 0}, clamp_to_config=False)
    with pytest.raises(ValueError):
        resolve_loop_limits(_LoopSec(), {"max_cost_usd": -1.0}, clamp_to_config=False)
    with pytest.raises(ValueError):
        resolve_loop_limits(_LoopSec(), {"approval_mode": "banana"}, clamp_to_config=False)


def test_limits_banner_is_portuguese_and_says_estimated():
    from bauer.serve_loop import resolve_loop_limits
    b = resolve_loop_limits(_LoopSec(), {}, clamp_to_config=False).banner_pt()
    assert "min" in b and "ferramenta" in b and "ESTIMADO" in b


# ─── endpoints (integração) ──────────────────────────────────────────────────

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bauer.server import create_app  # noqa: E402
from bauer.tool_router import ToolRouter  # noqa: E402


def _cfg(tmp_path: Path, *, kernel_enabled: bool = True) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(textwrap.dedent(f"""
        model:
          provider: openrouter
          name: deepseek/deepseek-v4-flash
        kernel:
          enabled: {str(kernel_enabled).lower()}
        loop:
          max_minutes: 5
          max_tool_calls: 50
          max_cost_usd: 1.0
        """), encoding="utf-8")
    return p


def _app(tmp_path: Path, cfg: Path, client: MagicMock):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    with patch("bauer.projects_registry._DEFAULT_REGISTRY", tmp_path / "p.json"), \
         patch("bauer.agent._try_parse_tool", return_value=None):
        return create_app(
            model_name="deepseek/deepseek-v4-flash", applied_context=4096,
            router=ToolRouter(workspace=ws), client=client, system_prompt="s",
            sessions_dir=tmp_path / "sessions", api_key="", rate_limit_requests=0,
            config_path=cfg,
        )


def _wait_done(tc: TestClient, run_id: str, timeout_s: float = 30.0) -> dict:
    # O worker do /loop inclui a avaliação governada do Kernel. Em Windows,
    # sob a carga do xdist, essa finalização pode esperar o agendamento do
    # processo por mais de 10s mesmo quando a rodada já terminou. O limite
    # continua finito, mas não transforma contenção normal do CI em falha.
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = tc.get(f"/loop/{run_id}").json()
        if body["state"] != "running":
            return body
        time.sleep(0.1)
    raise AssertionError(f"loop {run_id} não terminou em {timeout_s}s: {body}")


def test_loop_endpoint_runs_to_completion(tmp_path: Path):
    cfg = _cfg(tmp_path)
    client = MagicMock()
    responses = iter(["terminei a tarefa", "confirmo: completa"])
    client.chat_stream.side_effect = lambda m, msgs, *a, **k: iter([next(responses)])
    client._provider = "openrouter"
    app = _app(tmp_path, cfg, client)
    tc = TestClient(app)

    resp = tc.post("/loop", json={"message": "faça o site"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "running" and body["run_id"]
    # limites vieram do config (teto)
    assert body["limits"] == {"max_minutes": 5, "max_tool_calls": 50, "max_cost_usd": 1.0, "max_rounds": None}

    final = _wait_done(tc, body["run_id"])
    assert final["state"] == "completed" and final["stop_reason"] == "completed"
    assert final["rounds"] == 2
    assert "confirmo" in final["last_text"]

    # run persistido completed + trajetória do kernel (admissão)
    from bauer.core.runtime.run_manager import RunManager
    from bauer.core.runtime.state_store import JsonlStateStore
    store = JsonlStateStore(tmp_path / "sessions" / ".." / "runtime")
    run = RunManager(store=store).get_run(body["run_id"])
    assert run.status == "completed" and run.agent_id == "serve.loop"
    statuses = [r["status"] for r in store.list("runs") if r["id"] == body["run_id"]]
    assert statuses[:4] == ["created", "planning", "policy_check", "queued"]
    # eventos de rodada auditáveis
    from bauer.core.events.bus import EventBus
    types = [e.event_type for e in EventBus(store=store).list_events(run_id=body["run_id"])]
    assert types.count("loop.round.completed") == 2


def test_loop_stop_cancels_between_rounds(tmp_path: Path):
    import threading

    cfg = _cfg(tmp_path)
    client = MagicMock()
    started = threading.Event()

    def _slow(m, msgs, *a, **k):
        started.set()
        time.sleep(0.3)  # dá tempo do stop chegar entre rodadas
        return iter(["trabalhando sem parar"])

    client.chat_stream.side_effect = _slow
    client._provider = "openrouter"
    app = _app(tmp_path, cfg, client)
    tc = TestClient(app)

    run_id = tc.post("/loop", json={"message": "tarefa longa"}).json()["run_id"]
    assert started.wait(timeout=ANTI_HANG)
    resp = tc.post(f"/loop/{run_id}/stop")
    assert resp.status_code == 200

    final = _wait_done(tc, run_id)
    assert final["state"] == "stopped"

    from bauer.core.runtime.run_manager import RunManager
    from bauer.core.runtime.state_store import JsonlStateStore
    run = RunManager(store=JsonlStateStore(tmp_path / "sessions" / ".." / "runtime")).get_run(run_id)
    assert run.status == "cancelled"


def test_loop_kill_switch_blocks_admission(tmp_path: Path):
    from bauer.core.runtime.resilience import RuntimeControl
    from bauer.core.runtime.state_store import JsonlStateStore

    cfg = _cfg(tmp_path)
    client = MagicMock()
    client._provider = "openrouter"
    app = _app(tmp_path, cfg, client)
    RuntimeControl(store=JsonlStateStore(tmp_path / "sessions" / ".." / "runtime")).set_kill_switch(True)

    resp = TestClient(app).post("/loop", json={"message": "não deve iniciar"})
    assert resp.status_code == 503
    client.chat_stream.assert_not_called()


def test_loop_request_can_only_tighten_limits(tmp_path: Path):
    cfg = _cfg(tmp_path)
    client = MagicMock()
    responses = iter(["fim", "confirmo"])
    client.chat_stream.side_effect = lambda m, msgs, *a, **k: iter([next(responses)])
    client._provider = "openrouter"
    app = _app(tmp_path, cfg, client)

    body = TestClient(app).post("/loop", json={
        "message": "x", "max_minutes": 999, "max_tool_calls": 5, "max_cost_usd": 99.0,
    }).json()
    # 999 > teto(5) → clampa no teto; 5 < teto(50) → aceita; 99 > 1.0 → teto
    assert body["limits"] == {"max_minutes": 5, "max_tool_calls": 5, "max_cost_usd": 1.0, "max_rounds": None}


def test_loop_invalid_limits_returns_422_not_500(tmp_path: Path):
    """Regressão: limite inválido no request (max_minutes<=0) é erro do
    cliente — resolve_loop_limits levanta ValueError, que deve virar 422,
    não escapar como 500 com stacktrace."""
    cfg = _cfg(tmp_path)
    client = MagicMock()
    client._provider = "openrouter"
    app = _app(tmp_path, cfg, client)

    resp = TestClient(app).post("/loop", json={"message": "x", "max_minutes": 0})
    assert resp.status_code == 422
    client.chat_stream.assert_not_called()


def test_loop_works_without_kernel(tmp_path: Path):
    cfg = _cfg(tmp_path, kernel_enabled=False)
    client = MagicMock()
    responses = iter(["fim", "confirmo"])
    client.chat_stream.side_effect = lambda m, msgs, *a, **k: iter([next(responses)])
    client._provider = "openrouter"
    app = _app(tmp_path, cfg, client)
    tc = TestClient(app)

    run_id = tc.post("/loop", json={"message": "x"}).json()["run_id"]
    final = _wait_done(tc, run_id)
    assert final["state"] == "completed"


def test_budget_exhausted_shows_limit_state_not_failed(tmp_path: Path):
    """Atingir o orçamento é 'limite atingido', NÃO 'falhou' — e diz qual limite."""
    cfg = _cfg(tmp_path)
    client = MagicMock()
    client.chat_stream.side_effect = lambda m, msgs, *a, **k: iter(["trabalhando"])
    client._provider = "openrouter"

    # o turno sempre devolve muitas tools → estoura o teto de ferramentas.
    # patch em bauer.agent (import local no create_app) ANTES de montar o app.
    with patch("bauer.core.runtime.agno_turn.run_agno_round",
               return_value=("trabalhando", [{"tool": "t"}] * 60)):
        app = _app(tmp_path, cfg, client)
        tc = TestClient(app)
        run_id = tc.post("/loop", json={"message": "x", "max_tool_calls": 50}).json()["run_id"]
        final = _wait_done(tc, run_id)

    assert final["state"] == "limit"          # NÃO "failed"
    assert "limite de ferramentas" in (final["stop_reason"] or "")

    # o Run persiste como completed (limite não é falha de execução)
    from bauer.core.runtime.run_manager import RunManager
    from bauer.core.runtime.state_store import JsonlStateStore
    run = RunManager(store=JsonlStateStore(tmp_path / "sessions" / ".." / "runtime")).get_run(run_id)
    assert run.status == "completed"


def test_budget_exhausted_dimension_names_the_limit():
    from bauer.autonomous_budget import AutonomousBudget
    b = AutonomousBudget(max_cost_usd=1.0, max_wall_seconds=300, max_tool_calls=5)
    assert b.exhausted_dimension() is None
    for _ in range(5):
        b.consume_tool_call()
    assert "ferramentas" in (b.exhausted_dimension() or "")


def test_loop_status_exposes_activity_field(tmp_path: Path):
    """O status do loop inclui 'activity' (feedback ao vivo durante a rodada)."""
    cfg = _cfg(tmp_path)
    client = MagicMock()
    responses = iter(["fim", "confirmo"])
    client.chat_stream.side_effect = lambda m, msgs, *a, **k: iter([next(responses)])
    client._provider = "openrouter"
    app = _app(tmp_path, cfg, client)
    tc = TestClient(app)

    run_id = tc.post("/loop", json={"message": "x"}).json()["run_id"]
    # o campo existe no payload do status desde o início
    assert "activity" in tc.get(f"/loop/{run_id}").json()
    final = _wait_done(tc, run_id)
    assert final["activity"] == ""  # zerado ao concluir


def test_loops_list_endpoint(tmp_path: Path):
    cfg = _cfg(tmp_path)
    client = MagicMock()
    responses = iter(["fim", "confirmo"])
    client.chat_stream.side_effect = lambda m, msgs, *a, **k: iter([next(responses)])
    client._provider = "openrouter"
    app = _app(tmp_path, cfg, client)
    tc = TestClient(app)

    run_id = tc.post("/loop", json={"message": "x"}).json()["run_id"]
    _wait_done(tc, run_id)
    loops = tc.get("/loops").json()["loops"]
    assert any(item["run_id"] == run_id for item in loops)


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_loop_projects_playwright_card_and_resumes_only_after_decision(tmp_path, monkeypatch, decision):
    from bauer.shell_runner import ShellRunner, CommandResult

    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BAUER_APPROVAL_WAIT_SECONDS", "20")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    runner = ShellRunner(workspace=workspace)
    router = ToolRouter(workspace=workspace, shell_runner=runner)
    executed = []
    monkeypatch.setattr(runner, "_execute", lambda args: (
        executed.append(args) or CommandResult(command=args, returncode=0, stdout="ok", stderr="", elapsed_ms=1)
    ))
    calls = []

    def turn(cfg, active_router, ctx, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            output = active_router.execute_native_call("run_command", {"command": "playwright --token private-value"})
            return "ferramenta concluída", [{"tool": "run_command", "result": output}]
        return "validação concluída", []

    monkeypatch.setattr("bauer.core.runtime.agno_turn.run_agno_round", turn)
    monkeypatch.setattr("bauer.projects_registry._DEFAULT_REGISTRY", tmp_path / "projects.json")
    cfg = _cfg(tmp_path)
    app = create_app(model_name="m", applied_context=4096, router=router, client=MagicMock(),
                     system_prompt="test", sessions_dir=tmp_path / "sessions", config_path=cfg,
                     api_key="", rate_limit_requests=0)
    tc = TestClient(app)
    run_id = tc.post("/loop", json={"message": "validar navegador", "session_id": "loop-approval"}).json()["run_id"]
    try:
        deadline = time.monotonic() + 10
        status = {}
        while time.monotonic() < deadline:
            status = tc.get(f"/loop/{run_id}").json()
            # The approval record can be visible a moment before the loop
            # status projects waiting_approval; wait for both.
            if status.get("approvals") and status.get("state") == "waiting_approval":
                break
            time.sleep(0.025)
        assert status["state"] == "waiting_approval", status
        assert not executed
        card = status["approvals"][0]
        assert card["status"] == "pending"
        assert card["tool_name"] == "run_command"
        assert "playwright" in card["reason"]
        assert "private-value" not in str(status)
        assert "payload" not in card
        assert tc.post(f"/api/approvals/{card['id']}/{decision}").status_code == 200
        final = _wait_done(tc, run_id)
        assert final["state"] == ("completed" if decision == "approve" else "failed"), final
        assert bool(executed) == (decision == "approve")
        assert final["approvals"][0]["status"] == ("approved" if decision == "approve" else "denied")
    finally:
        tc.post(f"/loop/{run_id}/stop")


# ─── sprint 79: sem limite de iterações nem de custo ─────────────────────────

def test_zero_in_config_means_unlimited_loop():
    from types import SimpleNamespace

    from bauer.serve_loop import resolve_loop_limits

    section = SimpleNamespace(max_minutes=0, max_tool_calls=0, max_cost_usd=0.0,
                              max_rounds=0, approval_mode="threshold")
    limits = resolve_loop_limits(section, {}, clamp_to_config=True)
    assert (limits.max_minutes, limits.max_tool_calls, limits.max_cost_usd,
            limits.max_rounds) == (None, None, None, None)
    assert "sem limite" in limits.banner_pt()
    # Um cliente remoto pode pedir MENOS que "sem limite".
    tight = resolve_loop_limits(section, {"max_tool_calls": 7}, clamp_to_config=True)
    assert tight.max_tool_calls == 7 and tight.max_minutes is None
    budget = limits.budget()
    for _ in range(1000):  # muito além dos antigos 200 chamadas / 500 mil tokens
        budget.consume_llm_call(cost_usd=50.0, output_tokens=10_000)
        budget.consume_tool_call()
    assert not budget.is_exhausted
    assert budget.to_dict()["max_llm_calls"] is None


def test_loop_budget_has_no_hidden_llm_call_cap():
    """Na Beelink um loop parou com "[Limite de iterações atingido]" porque o
    AutonomousBudget herdava max_llm_calls=200, fora do config."""
    from bauer.serve_loop import ResolvedLoopLimits

    limits = ResolvedLoopLimits(max_minutes=525_600, max_tool_calls=100_000_000,
                                max_cost_usd=1_000_000.0)
    budget = limits.budget()
    for _ in range(201):
        budget.consume_llm_call(output_tokens=5_000)
    assert not budget.is_exhausted


def test_unlimited_rounds_go_past_the_old_hard_cap():
    from bauer.serve_loop import MAX_ROUNDS_HARD_CAP

    ctx = _Ctx()
    calls = {"n": 0}

    def _turn():
        calls["n"] += 1
        if calls["n"] > MAX_ROUNDS_HARD_CAP + 5:
            return ("terminei", [])
        return ("trabalhando", [{"tool": "read_file", "budget_accounted": True}])

    stop, rounds, _, _ = run_loop_rounds(goal="x", ctx=ctx, turn_fn=_turn,
                                         budget=_budget(tools=10**9, secs=10**9),
                                         max_rounds=None)
    assert stop == "completed" and rounds > MAX_ROUNDS_HARD_CAP
