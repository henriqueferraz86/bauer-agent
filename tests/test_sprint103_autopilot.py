"""Sprint 103: meta do autopilot roda, com teto, prova e botão de parada.

O worker é um processo real; só o `bauer run` é trocado por um script que grava
a prova no mesmo lugar em que a governança grava.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

import bauer.task_dispatcher as td
import bauer.workspace_manager_factory as factory
from bauer.autopilot import AutopilotController
from bauer.config_loader import BauerConfig
from bauer.core.runtime.resilience import (
    KILL_SWITCH_ROOTS_ENV,
    RuntimeControl,
    any_kill_switch_enabled,
    kill_switch_roots,
)
from bauer.goal_tracker import GoalTracker
from bauer.task_dispatcher import TaskDispatcher
from bauer.workspace_manager_factory import get_workspace_manager

WORKER = """
import os, sys
from bauer.core.runtime.state_store import SqliteStateStore
if {falha}: sys.exit(1)
if {prova}:
    SqliteStateStore(os.environ["BAUER_KERNEL_RUNTIME_ROOT"]).upsert("runs", {{
        "id": "k1", "session_id": "s", "agent_id": "cli.run", "runtime_adapter": "agno",
        "status": "completed", "cost_estimate": {custo}, "usage_known": {conhecido},
        "tool_calls_count": 2, "llm_calls_count": 1, "elapsed_seconds": 3.0,
        "validation_passed": True,
        "validation_results": [{{"gate": "g", "passed": True, "reason": ""}}],
        "input": {{"autopilot_dispatch": {{
            "task_id": os.environ["BAUER_KANBAN_TASK"],
            "claim_id": os.environ["BAUER_KANBAN_CLAIM_ID"],
            "dispatcher_run_id": os.environ["BAUER_KANBAN_RUN_ID"], "gate_names": ["g"]}}}}}})
print("feito")
"""


@pytest.fixture(params=["markdown", "sqlite"])
def ws(request, tmp_path, monkeypatch):
    monkeypatch.setattr(factory, "resolve_task_backend", lambda override=None: override or request.param)
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BAUER_TASK_WORKTREE", "0")
    monkeypatch.delenv(KILL_SWITCH_ROOTS_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(
        "model:\n  provider: ollama\n  name: m\nautopilot:\n  approval_mode: threshold\n", encoding="utf-8")
    pasta = tmp_path / "ws"
    pasta.mkdir()
    return pasta


@pytest.fixture
def worker(monkeypatch):
    comandos: list[list[str]] = []
    original = td._bounded_worker_command

    def usar(falha=False, prova=True, custo=0.25, conhecido=True):
        codigo = WORKER.format(falha=falha, prova=prova, custo=custo, conhecido=conhecido)

        def comando(*args, **kwargs):
            comandos.append(original(*args, **kwargs))
            return [sys.executable, "-c", codigo]
        monkeypatch.setattr(td, "_bounded_worker_command", comando)
        return comandos
    return usar


def _meta(ws, **limites):
    wm = get_workspace_manager(ws)
    base = {"goal_id": "g1", "budget_max_cost_usd": 1, "budget_max_minutes": 10,
            "budget_max_tool_calls": 50}
    task = wm.add_task("passo", metadata={**base, **limites})
    TaskDispatcher(ws).mark_ready(task.id)
    return task.id


def _despacha(ws):
    cfg = ws.parent / "config.yaml"
    return TaskDispatcher(ws).dispatch_once(spawn_background=False, config=cfg, models=cfg)


def _task(ws, tid):
    return get_workspace_manager(ws).get_task(tid)


def _valor(cmd, opcao):
    return cmd[cmd.index(opcao) + 1]


def test_meta_com_teto_conclui_com_comprovante(ws, worker):
    comandos = worker()
    tid = _meta(ws)
    _despacha(ws)
    task = _task(ws, tid)
    assert task.status == "DONE", task.metadata.get("last_error")
    recibo = json.loads(task.metadata["gate_receipt"])
    assert (recibo["cost_usd"], recibo["tool_calls"], recibo["gate_names"]) == (0.25, 2, ["g"])
    [cmd] = comandos
    assert cmd[3] == "run"
    assert float(_valor(cmd, "--max-cost")) == 1
    assert (_valor(cmd, "--max-minutes"), _valor(cmd, "--max-tool-calls")) == ("10", "50")
    assert _valor(cmd, "--approval") == "threshold"


def test_segundo_passo_recebe_so_o_que_sobrou(ws, worker):
    comandos = worker(custo=0.6)
    a = _meta(ws)
    _despacha(ws)
    b = _meta(ws)
    _despacha(ws)
    assert [_task(ws, t).status for t in (a, b)] == ["DONE", "DONE"]
    assert float(_valor(comandos[1], "--max-cost")) == pytest.approx(0.4)
    assert _valor(comandos[1], "--max-tool-calls") == "48"
    # 1,2 gasto de 1,0: o terceiro passo nem começa.
    c = _meta(ws)
    _despacha(ws)
    assert _task(ws, c).status == "BLOCKED" and len(comandos) == 2


@pytest.mark.parametrize("worker_kw, erro", [
    ({"falha": True}, "worker exit"),
    ({"prova": False}, "sem prova"),
    ({"conhecido": False}, "custo do run desconhecido"),
])
def test_sem_sucesso_provado_bloqueia_e_nao_repete(ws, worker, worker_kw, erro):
    comandos = worker(**worker_kw)
    tid = _meta(ws)
    _despacha(ws)
    _despacha(ws)
    task = _task(ws, tid)
    assert task.status == "BLOCKED" and erro in task.metadata["last_error"]
    assert len(comandos) == 1


def test_tetos_padrao_enormes_nao_quebram_a_espera(ws, worker):
    comandos = worker()
    tid = _meta(ws, budget_max_cost_usd=0, budget_max_minutes=525_600, budget_max_tool_calls=100_000_000)
    _despacha(ws)
    assert _task(ws, tid).status == "DONE"
    assert "--max-cost" not in comandos[0]


def test_reserva_dura_mais_que_a_meta(ws):
    tid = _meta(ws, budget_max_minutes=120)
    d = TaskDispatcher(ws, claim_ttl_seconds=1, stale_seconds=0)
    d.claim_next()
    get_workspace_manager(ws).update_task_metadata(tid, metadata={"heartbeat_at": "2000-01-01T00:00:00+00:00"})
    assert d.reclaim_stale() == []


def test_controlador_e_dispatcher_levam_a_meta_ate_o_fim(ws, worker):
    worker()
    cfg = BauerConfig.model_validate({
        "model": {"provider": "ollama", "name": "m"},
        "autopilot": {"enabled": True, "mission": "Escreva o relatorio", "max_cost_usd": 1.0,
                      "max_minutes": 5, "max_tool_calls": 20},
    })
    tracker = GoalTracker(db_path=ws.parent / "goals.db")
    c = AutopilotController(ws, config=cfg, tracker=tracker, kill_switch=lambda: False)
    motivos = []
    for _ in range(6):
        motivos.append(c.tick().reason)
        if motivos[-1] == "goal_completed":
            break
        _despacha(ws)
    assert motivos[-1] == "goal_completed", motivos


# ── botão de parada ──────────────────────────────────────────────────────────


def test_parada_vale_no_workspace_na_pasta_atual_e_no_supervisor(tmp_path, monkeypatch):
    atual, area, sup = tmp_path / "app", tmp_path / "ws", tmp_path / "sup"
    atual.mkdir()
    monkeypatch.chdir(atual)
    monkeypatch.setenv(KILL_SWITCH_ROOTS_ENV, str(sup))
    raizes = kill_switch_roots(area)
    assert raizes == [sup, area / "memory" / "runtime", atual / "memory" / "runtime"]
    assert not any_kill_switch_enabled(raizes)
    assert not any(r.exists() for r in raizes)  # consultar não cria pasta
    for raiz in raizes:
        RuntimeControl(root=raiz).set_kill_switch(True)
        assert any_kill_switch_enabled(raizes)
        RuntimeControl(root=raiz).set_kill_switch(False)
        assert not any_kill_switch_enabled(raizes)


def test_worker_herda_paradas_e_home_sem_segredos(ws, monkeypatch):
    monkeypatch.setenv(KILL_SWITCH_ROOTS_ENV, str(ws.parent / "painel"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "segredo")
    env = td._worker_env(_task(ws, _meta(ws)), ws / "worktree", repo_workspace=ws)
    raizes = env[KILL_SWITCH_ROOTS_ENV].split(os.pathsep)
    assert str(ws.parent / "painel") in raizes
    assert str(ws / "memory" / "runtime") in raizes  # o do repo, não o do worktree
    assert env["BAUER_HOME"] == os.environ["BAUER_HOME"]
    assert "OPENROUTER_API_KEY" not in env


def test_worker_abre_o_mesmo_quadro_do_dispatcher(tmp_path, monkeypatch):
    """O worker roda em outra pasta: pela config de lá, abriria outro quadro."""
    aqui, la = tmp_path / "aqui", tmp_path / "la"
    aqui.mkdir()
    la.mkdir()
    (aqui / "config.yaml").write_text(
        "model:\n  provider: ollama\n  name: m\nagent:\n  task_backend: sqlite\n", encoding="utf-8")
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BAUER_TASK_BACKEND", raising=False)
    monkeypatch.chdir(aqui)
    tid = _meta(aqui / "ws")
    env = td._worker_env(_task(aqui / "ws", tid), aqui / "ws")
    codigo = ("import sys; from bauer.workspace_manager_factory import get_workspace_manager as g; "
              "print(type(g(sys.argv[1])).__name__, g(sys.argv[1]).get_task(sys.argv[2]).metadata['goal_id'])")
    out = subprocess.run([sys.executable, "-c", codigo, str(aqui / "ws"), tid], cwd=la, env=env,
                         capture_output=True, text=True)
    assert out.stdout.split() == ["WorkspaceManagerSqlite", "g1"], out.stderr


def test_agente_nao_fecha_a_propria_meta(ws, monkeypatch):
    from bauer.tool_router import ToolRouter

    tid = _meta(ws)
    task = TaskDispatcher(ws).claim_next()
    for k, v in {"TASK": tid, "CLAIM_ID": task.metadata["claim_id"], "RUN_ID": task.metadata["run_id"]}.items():
        monkeypatch.setenv(f"BAUER_KANBAN_{k}", v)
    saida = ToolRouter(ws)._kanban_complete({"task_id": tid, "result": "pronto"})
    depois = _task(ws, tid)
    assert "conferida" in saida
    assert depois.status == "IN_PROGRESS" and depois.metadata["claim_id"] == task.metadata["claim_id"]


def test_bauer_run_aceita_as_opcoes_que_o_dispatcher_passa(ws):
    """O defeito original: opção inexistente só aparecia ao executar."""
    ajuda = subprocess.run([sys.executable, "-m", "bauer.cli", "run", "--help"], capture_output=True,
                           text=True, encoding="utf-8", env={**os.environ, "COLUMNS": "200"}).stdout
    task = TaskDispatcher(ws).claim_next() if _meta(ws) else None
    cmd = td._bounded_worker_command(task, ws, config="c", models="m",
                                     limits=td._goal_limits(task, ws.parent / "config.yaml"))
    opcoes = [p for p in cmd if p.startswith("--")]
    assert "--max-cost" in opcoes and all(o in ajuda for o in opcoes)
