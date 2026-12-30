"""Sprint 102: o `bauer daemon` executa de verdade as tasks READY do quadro.

O worker aqui é um processo real; só o comando `bauer run` é trocado por um
script que imita o contrato dele (exit code e relatório de consumo).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import pytest

import bauer.task_dispatcher as td
import bauer.workspace_manager_factory as factory
from bauer.daemon import BauerDaemon, DaemonConfig
from bauer.task_dispatcher import TaskDispatcher, WorkerLimits
from bauer.workspace_manager_factory import get_workspace_manager

LIMITES = WorkerLimits(max_cost_usd=0.5, max_minutes=1, max_tool_calls=5, timeout_s=20)
USO = {"cost_usd": 0.01, "cost_known": True, "llm_calls": 2, "tool_calls": 1}


@pytest.fixture(params=["markdown", "sqlite"])
def ws(request, tmp_path, monkeypatch):
    # Os dois quadros guardam metadados e promovem tasks de formas diferentes.
    monkeypatch.setattr(factory, "resolve_task_backend", lambda override=None: override or request.param)
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BAUER_TASK_WORKTREE", "0")
    pasta = tmp_path / "ws"
    pasta.mkdir()
    (tmp_path / "config.yaml").write_text("agent: {}\n", encoding="utf-8")
    return pasta


@pytest.fixture
def worker(monkeypatch):
    """Troca o `bauer run` por um script; devolve os tetos que cada task recebeu."""
    recebidos: list[WorkerLimits] = []

    def usar(codigo: str) -> list[WorkerLimits]:
        def comando(task, workspace, *, config, models, limits):
            recebidos.append(limits)
            return [sys.executable, "-c", codigo, task.id]
        monkeypatch.setattr(td, "_bounded_worker_command", comando)
        return recebidos
    return usar


def _grava_uso(uso=USO, saida=0, antes="") -> str:
    return (f"import json,os,sys,time\n{antes}\n"
            f"open(os.environ['BAUER_USAGE_REPORT_PATH'],'w').write({json.dumps(json.dumps(uso))})\n"
            f"print('feito'); sys.exit({saida})")


def _nova(ws, titulo="t", pronta=True, **metadata):
    wm = get_workspace_manager(ws)
    task = wm.add_task(titulo)
    if metadata:
        wm.update_task_metadata(task.id, metadata=metadata)
    if pronta:
        TaskDispatcher(ws).mark_ready(task.id)
    return task.id


def _status(ws, task_id):
    return get_workspace_manager(ws).get_task(task_id).status


def _roda(ws, ate, **cfg):
    """Sobe o daemon até `ate(daemon)` valer (ou 90 s: abrir um worker no Windows do CI já levou 23 s)."""
    base = dict(workspace=ws, config=ws.parent / "config.yaml", models=ws.parent / "models.yaml",
                workers=1, poll_interval_seconds=0.02, budget_check_interval_seconds=0.05,
                heartbeat_interval_seconds=0.05, supervisor_backoff_base=0.01,
                state_dir=ws.parent / "daemon")
    daemon = BauerDaemon(DaemonConfig(**{**base, **cfg}))

    async def principal():
        async def vigia():
            fim = time.monotonic() + 90
            try:
                while time.monotonic() < fim and not ate(daemon) and not daemon._shutdown_event.is_set():
                    await asyncio.sleep(0.02)
            finally:  # se `ate` falhar, o teste falha em vez de rodar para sempre
                if not daemon._shutdown_event.is_set():
                    daemon.request_shutdown("teste")
        v = asyncio.create_task(vigia())
        codigo = await daemon.start()
        await v
        return codigo
    return daemon, asyncio.run(principal())


def test_pega_e_conclui_task_ready(ws, worker):
    worker(_grava_uso())
    tid = _nova(ws)
    d, codigo = _roda(ws, lambda d: d._tasks_completed)
    assert (codigo, _status(ws, tid)) == (0, "DONE")
    assert d._budget._cost_usd == pytest.approx(0.01)
    assert (d._budget._llm_calls, d._budget._tool_calls) == (2, 1)
    assert not d._reserved


def test_worker_que_falha_nunca_vira_concluida(ws, worker):
    worker(_grava_uso(saida=2))
    tid = _nova(ws)
    d, codigo = _roda(ws, lambda d: _status(ws, tid) == "FAILED")
    assert _status(ws, tid) == "FAILED"
    assert (d._tasks_completed, d._tasks_failed) == (0, 2)  # uma nova tentativa
    assert codigo == 0  # falha da task não derruba o daemon


def test_so_pega_o_que_foi_liberado_e_deixa_autopilot_e_orquestracao(ws, worker):
    recebidos = worker(_grava_uso())
    todo = _nova(ws, "todo", pronta=False)
    meta = _nova(ws, "meta", goal_id="g1")
    no = _nova(ws, "no", orchestration_run="r1", orchestration_step="1")
    t0 = time.monotonic()
    _roda(ws, lambda d: time.monotonic() - t0 > 0.6)
    assert recebidos == []
    # No SQLite a TODO vira READY sozinha; o que importa é não ser executada.
    assert _status(ws, todo) in ("TODO", "READY")
    assert [_status(ws, t) for t in (meta, no)] == ["READY", "READY"]


def test_sem_relatorio_cobra_o_teto_e_para(ws, worker):
    worker("import sys; sys.exit(1)")
    _nova(ws)
    d, _ = _roda(ws, lambda d: d._shutdown_event.is_set(), max_cost_usd=0.2)
    assert d._budget.remaining_cost_usd() == 0
    assert d._shutdown_reason in ("budget_exhausted", "teste")
    assert d._tasks_failed == 1


def test_custo_desconhecido_cobra_o_teto(ws, worker):
    worker(_grava_uso({**USO, "cost_known": False}))
    _nova(ws)
    d, _ = _roda(ws, lambda d: d._tasks_completed, max_cost_usd=0.2)
    assert d._budget._cost_usd == pytest.approx(0.2)


def test_dois_workers_dividem_o_saldo(ws, worker):
    recebidos = worker(_grava_uso(antes="time.sleep(0.6)"))
    _nova(ws, "a")
    _nova(ws, "b")
    _roda(ws, lambda d: d._tasks_completed == 2, workers=2, max_cost_usd=1.0, max_tool_calls=10)
    assert len(recebidos) == 2
    assert sum(r.max_cost_usd for r in recebidos) <= 1.0 + 1e-9
    assert sum(r.max_tool_calls for r in recebidos) <= 10


def test_kill_switch_impede_novas_tasks(ws, worker):
    from bauer.core.runtime.resilience import RuntimeControl
    recebidos = worker(_grava_uso())
    tid = _nova(ws)
    RuntimeControl(root=ws / "memory" / "runtime").set_kill_switch(True)
    t0 = time.monotonic()
    _roda(ws, lambda d: time.monotonic() - t0 > 0.5)
    assert recebidos == [] and _status(ws, tid) == "READY"


def test_quadro_ilegivel_derruba_em_vez_de_rodar_em_falso(ws, worker, monkeypatch):
    worker(_grava_uso())

    def quebra(self, **_kw):
        raise RuntimeError("quadro ilegivel")
    monkeypatch.setattr(TaskDispatcher, "claim_next", quebra)
    d, codigo = _roda(ws, lambda d: False, supervisor_max_restarts=2)
    assert codigo == 1 and "exceeded_restarts" in d._shutdown_reason


def test_cancelada_durante_a_execucao_nao_vira_done(ws, worker):
    worker(_grava_uso(antes="time.sleep(1.0)"))
    _nova(ws)
    disp = TaskDispatcher(ws)
    task = disp.claim_next()

    def cancela():
        fim = time.monotonic() + 10
        while time.monotonic() < fim and not get_workspace_manager(ws).get_task(task.id).metadata.get("worker_pid"):
            time.sleep(0.02)
        TaskDispatcher(ws).cancel_task(task.id)
    import threading
    t = threading.Thread(target=cancela)
    t.start()
    r = disp.run_claimed_worker(task.id, claim_id=task.metadata["claim_id"], limits=LIMITES)
    t.join()
    assert not r.success and _status(ws, task.id) == "BLOCKED"


@pytest.mark.parametrize("saida, esperado", [(0, "DONE"), (2, "FAILED")])
def test_worker_que_fecha_a_propria_task_vale_o_veredito_do_processo(ws, worker, saida, esperado):
    """A tool kanban_complete marca DONE e solta o claim antes de o processo sair."""
    fecha = ("sys.path.insert(0, " + repr(os.getcwd()) + ")\n"
             "import bauer.workspace_manager_factory as f\n"
             f"f.resolve_task_backend = lambda o=None: {factory.resolve_task_backend()!r}\n"
             f"wm = f.get_workspace_manager({str(ws)!r})\n"
             "wm.update_task_status(sys.argv[1], 'DONE')\n"
             "wm.update_task_metadata(sys.argv[1], metadata={'claim_id': None})")
    worker(_grava_uso(saida=saida, antes=fecha))
    tid = _nova(ws)
    d, _ = _roda(ws, lambda d: d._tasks_completed or d._tasks_failed == 2)
    assert _status(ws, tid) == esperado
    assert (d._tasks_completed, d._tasks_failed) == ((1, 0) if saida == 0 else (0, 2))


def test_timeout_mata_tambem_os_filhos(ws, worker, tmp_path):
    if os.name == "nt":
        pytest.skip("grupo de processos é POSIX")
    marca = tmp_path / "vivo"
    filho = f"import time;time.sleep(3);open({str(marca)!r},'w').write('x')"
    worker(f"import subprocess,sys,time\nsubprocess.Popen([sys.executable,'-c',{filho!r}])\ntime.sleep(30)")
    _nova(ws)
    disp = TaskDispatcher(ws)
    task = disp.claim_next()
    limites = WorkerLimits(max_cost_usd=1, max_minutes=1, max_tool_calls=1, timeout_s=1)
    r = disp.run_claimed_worker(task.id, limits=limites)
    assert "timeout" in r.error and r.usage is None
    time.sleep(3.2)
    assert not marca.exists()


def test_outro_despachante_nao_toma_task_com_worker_recem_encerrado(ws):
    _nova(ws)
    disp = TaskDispatcher(ws)
    task = disp.claim_next()
    get_workspace_manager(ws).update_task_metadata(task.id, metadata={"worker_pid": 2**22 - 3})
    assert TaskDispatcher(ws).detect_crashed_workers() == []
    get_workspace_manager(ws).update_task_metadata(task.id, metadata={"supervisor_pid": 2**22 - 3})
    assert TaskDispatcher(ws).detect_crashed_workers()
    assert _status(ws, task.id) == "READY"


def test_comando_real_so_usa_opcoes_que_o_bauer_run_tem(ws):
    import typer

    from bauer.cli import app
    _nova(ws)
    task = TaskDispatcher(ws).claim_next()
    cmd = td._bounded_worker_command(task, ws, config="c.yaml", models="m.yaml", limits=LIMITES)
    run = typer.main.get_command(app).commands["run"]
    existentes = {o for p in run.params for o in p.opts}
    assert {a for a in cmd[5:] if a.startswith("--")} <= existentes


def test_caminhos_inexistentes_sao_recusados(tmp_path):
    from typer.testing import CliRunner

    from bauer.cli import app
    r = CliRunner().invoke(app, ["daemon", "start", "--foreground", "--workspace", str(tmp_path / "nao")])
    assert r.exit_code == 1 and "não encontrado" in r.output
