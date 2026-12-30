"""Pedido cortado por reinício: fecha, avisa, guarda o que foi feito e retoma uma vez."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from bauer import turn_recovery as tr
from bauer.core.runtime.resilience import RunHeartbeat, RuntimeControl
from bauer.core.runtime.run_manager import RunManager
from tests.test_chat_project_context import chat_projects  # noqa: F401
from tests.turnos import como_rodada

ASK = "Feche a tarefa T1"


def _cut(app, *, endpoint="/stream", message=ASK, sid="sessao-1", status="running", started=True):
    """Deixa no disco o que um processo morto deixa: execução aberta e eventos, sem conversa."""
    recovery = app.state.turn_recovery
    runs, bus = recovery._b.run_manager, recovery._b.event_bus
    run = runs.create_run(session_id=sid, agent_id="serve.stream", runtime_adapter="agno",
                          input={"message": message, "endpoint": endpoint}, status=status)
    if started:
        RunHeartbeat(store=bus.store).bater(run.id)
    for kind, tool, data in (
        ("tool.call.requested", "kanban_read", {"args": {"mode": "list"}, "permission": "read"}),
        ("tool.call.completed", "kanban_read", {"result_preview": "3 tarefas"}),
        ("tool.call.requested", "kanban_write", {"args": {"action": "complete", "task_id": "T1"}, "permission": "write"}),
        ("tool.call.completed", "kanban_write", {"result_preview": "T1 done"}),
        ("tool.call.requested", "run_command", {"args": {"command": "deploy sk-abcdefghijklmnopqrstuvwx"}, "permission": "execute"}),
    ):
        bus.publish(kind, run_id=run.id, session_id=sid, tool_name=tool, status="x", data=data)
    return run


def _history(app, sid="sessao-1"):
    return app.state.turn_recovery._b.sessions.load(sid)


@pytest.fixture
def app(chat_projects):  # noqa: F811
    return chat_projects[0]()


def test_cut_request_is_closed_told_and_queued_for_resume(app):
    run = _cut(app)
    [resume] = app.state.turn_recovery.repair()
    closed = app.state.turn_recovery._b.run_manager.get_run(run.id)
    assert (closed.status, closed.error) == ("failed", tr.INTERRUPTED_ERROR)
    user, details, note = _history(app)
    assert user["content"] == ASK and ASK in resume.message and resume.message.startswith(tr.RESUME_PREFIX)
    assert 'kanban_write {"action": "complete", "task_id": "T1"}: concluída. T1 done' in details["content"]
    assert "run_command" in details["content"] and "sem desfecho" in details["content"]
    assert "Já estava feito:\n- `kanban_write` complete T1" in note["content"]
    assert "Ficou sem confirmação: `run_command`" in note["content"] and "Vou retomar" in note["content"]
    assert "kanban_read" not in note["content"]
    assert "abcdefghijklmnopqrstuvwx" not in str(_history(app))
    assert app.state.turn_recovery.repair() == []


def test_resume_runs_the_real_chat_turn_with_the_steps(app, monkeypatch):
    seen = {}

    def turn(ctx, *args, **kwargs):
        seen["messages"] = list(ctx.messages)
        ctx.add_assistant("Terminei o que faltava")
        return "Terminei o que faltava", []

    monkeypatch.setattr("bauer.core.runtime.agno_turn.run_agno_round", como_rodada(turn))
    _cut(app)
    app.state.turn_recovery.start()
    limit = time.monotonic() + 20
    while time.monotonic() < limit and _history(app)[-1]["content"] != "Terminei o que faltava":
        time.sleep(0.05)
    assert '"task_id": "T1"}: concluída' in str(seen["messages"])
    with TestClient(app) as client:
        shown = client.get("/sessions/sessao-1/messages").json()["messages"]
        assert [m["role"] for m in shown] == ["user", "assistant", "user", "assistant"]
        assert "Ações registradas" not in str(shown)


def test_failed_resume_is_told(app, monkeypatch):
    monkeypatch.setattr("bauer.core.runtime.agno_turn.run_agno_round",
                        como_rodada(lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))))
    _cut(app)
    [resume] = app.state.turn_recovery.repair()
    app.state.turn_recovery.resume(resume)
    assert "Não consegui retomar" in _history(app)[-1]["content"]


@pytest.mark.parametrize("case", ["old", "resumed_before", "chat_api", "blocked"])
def test_does_not_resume_by_itself(app, tmp_path, case):
    recovery = app.state.turn_recovery
    _cut(app, message=tr.RESUME_PREFIX + ASK if case == "resumed_before" else ASK,
         endpoint="/chat" if case == "chat_api" else "/stream")
    if case == "old":
        recovery._clock = lambda: datetime.now(timezone.utc) + timedelta(minutes=16)
    if case == "blocked":
        RuntimeControl(root=tmp_path / "runtime").set_kill_switch(True)
    assert recovery.repair() == []
    assert "Mande “continue”" in _history(app)[-1]["content"]


def test_waiting_approval_is_cut_only_if_the_turn_had_started(app):
    recovery = app.state.turn_recovery
    kept = _cut(app, sid="sessao-a", status="waiting_approval", started=False)
    lost = _cut(app, sid="sessao-b", status="waiting_approval")
    assert [item.session_id for item in recovery.repair()] == ["sessao-b"]
    assert recovery._b.run_manager.get_run(kept.id).status == "waiting_approval"
    assert recovery._b.run_manager.get_run(lost.id).status == "failed"


def test_finished_conversation_and_loop_are_left_alone(app):
    recovery = app.state.turn_recovery
    _cut(app)
    recovery._b.sessions.save("sessao-1", [{"role": "user", "content": ASK}, {"role": "assistant", "content": "Pronto"}])
    loop = _cut(app, endpoint="/loop", sid="sessao-2")
    assert recovery.repair() == [] and len(_history(app)) == 2
    assert recovery._b.run_manager.get_run(loop.id).status == "running"


@pytest.mark.skipif(os.name != "posix", reason="trava entre processos é POSIX")
def test_turn_of_another_live_process_is_not_touched(app, tmp_path):
    run = _cut(app)
    code = ("import sys,time\nfrom bauer.session_store import SessionStore\n"
            f"with SessionStore({str(tmp_path / 'sessions')!r}).turn('sessao-1'):\n    print('ok', flush=True)\n    time.sleep(60)")
    other = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline().strip() == "ok"
        assert app.state.turn_recovery.repair() == []
        assert app.state.turn_recovery._b.run_manager.get_run(run.id).status == "running"
    finally:
        other.kill()
        other.wait()
    assert len(app.state.turn_recovery.repair()) == 1


def test_activity_tells_working_from_stalled_and_interrupted(app, monkeypatch):
    from bauer import server_activity

    recovery = app.state.turn_recovery
    run = _cut(app)
    show = lambda: server_activity.build_chat_activity(recovery._b.run_manager, recovery._b.event_bus, "sessao-1")["runs"][0]  # noqa: E731
    assert show()["stalled"] is False and show()["idle_seconds"] < 30
    monkeypatch.setattr(server_activity, "STALLED_AFTER", timedelta(seconds=0))
    time.sleep(1.1)
    assert show()["stalled"] is True and show()["idle_seconds"] >= 1
    recovery.repair()
    assert show()["interrupted"] is True and show()["stalled"] is False
    assert recovery._b.run_manager.get_run(run.id).status == "failed"


def test_stream_turn_beats_while_it_works(app, monkeypatch, tmp_path):
    monkeypatch.setattr("bauer.core.runtime.agno_turn.run_agno_round", como_rodada(lambda ctx, *a, **k: ("ok", [])))
    with TestClient(app) as client:
        run_id = client.get("/stream", params={"message": "oi"}).headers["X-Bauer-Run-ID"]
    store = app.state.turn_recovery._b.event_bus.store
    assert RunHeartbeat(store=store).ultimo(run_id).pid == os.getpid()
    assert not [t for t in threading.enumerate() if t.name == f"pulso-{run_id}"]


def test_wait_idle_command(tmp_path):
    from typer.testing import CliRunner

    from bauer.cli import app as cli

    runs = RunManager(root=tmp_path)
    run = runs.create_run(session_id="s", agent_id="a", runtime_adapter="agno", input={}, status="running")
    call = lambda: CliRunner().invoke(cli, ["runtime", "wait-idle", "--timeout", "0", "--state-dir", str(tmp_path)])  # noqa: E731
    assert call().exit_code == 1
    runs.complete_run(run.id, output={})
    assert call().exit_code == 0


def test_repeated_actions_are_grouped_for_people_and_distinct_for_the_model(app):
    recovery = app.state.turn_recovery
    run = recovery._b.run_manager.create_run(session_id="s1", agent_id="a", runtime_adapter="agno",
                                             input={"message": ASK, "endpoint": "/stream"}, status="running")
    for line in ("um", "dois"):
        for kind, data in (("requested", {"args": {"path": "d.txt", "content": line}, "permission": "write"}), ("completed", {})):
            recovery._b.event_bus.publish(f"tool.call.{kind}", run_id=run.id, session_id="s1", tool_name="append_file", data=data)
    recovery.repair()
    _, details, note = _history(app, "s1")
    assert "`append_file` d.txt (2 vezes)" in note["content"]
    assert '"content": "um"' in details["content"] and '"content": "dois"' in details["content"]
