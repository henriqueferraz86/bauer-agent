"""Tarefas agendadas: rodam na hora, uma vez, no projeto certo e sem aprovar nada sozinhas."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from bauer import scheduled_tasks as st
from bauer.automation_store import next_run_after, parse_schedule
from bauer.mcp_server import McpToolFailure

UTC = timezone.utc
START = datetime(2027, 1, 4, 11, 0, tzinfo=UTC)  # segunda, 08:00 em São Paulo
SP = "America/Sao_Paulo"


class World:
    def __init__(self, root):
        self.now, self.calls, self.killed, self.outcome = START, [], False, "feito"
        self.waiting = None
        self.projects = [{"id": "p1", "name": "Loja"}]
        self.root = root
        self.tasks = self.open()

    def open(self):
        return st.ScheduledTasks(self.root, st.Backend(
            run_turn=self.turn, run_status=lambda _run: "waiting_approval" if self.waiting else "running",
            projects=lambda: self.projects, kill_switch=lambda: self.killed), clock=lambda: self.now)

    def turn(self, message, session, project, on_run):
        self.calls.append((message, project, st.IN_SCHEDULED_RUN.get()))
        on_run("run-1")
        if self.waiting:
            self.waiting.wait(5)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def create(self, name="Resumo", **kw):
        return self.tasks.create(**{"name": name, "prompt": "resuma", "schedule": "daily 09:00", "tz": SP, **kw})

    def at(self, moment):
        self.now = moment
        self.tasks.tick()

    def one(self):
        return self.tasks.list()["tasks"][0]

    def settled(self):
        deadline = time.monotonic() + 5
        while self.tasks._running and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not self.tasks._running
        return self.one()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_runs_at_the_local_time_and_only_once(world):
    assert world.create()["next_run_at"] == "2027-01-04T12:00:00+00:00"
    world.at(START + timedelta(minutes=59))
    assert not world.calls
    world.at(START + timedelta(minutes=60, seconds=5))
    task = world.settled()
    world.tasks.tick()
    world.settled()
    assert len(world.calls) == 1 and "resuma" in world.calls[0][0]
    assert world.calls[0][1:] == (st.NO_PROJECT, True)
    assert task["next_run_at"] == "2027-01-05T12:00:00+00:00"
    assert (task["runs"][0]["status"], task["runs"][0]["answer"], task["run_count"]) == ("completed", "feito", 1)


def test_project_is_kept_and_a_removed_project_fails_instead_of_running_elsewhere(world):
    assert world.create(project="loja")["project"] == {"id": "p1", "name": "Loja"}
    world.tasks.run_now("Resumo")
    world.settled()
    assert world.calls[0][1] == "p1"
    world.projects = []
    world.tasks.run_now("Resumo")
    assert "não está mais registrado" in world.settled()["runs"][0]["error"]
    assert len(world.calls) == 1


def test_missed_time_is_recorded_not_replayed(world):
    world.create()
    world.at(START + timedelta(days=3, hours=6))
    task = world.settled()
    assert not world.calls and task["runs"][0]["status"] == "skipped" and "desligado" in task["runs"][0]["error"]
    assert task["next_run_at"] == "2027-01-08T12:00:00+00:00"


def test_slow_task_does_not_overlap_and_shows_the_pending_approval(world):
    world.create(schedule="every 10m")
    world.waiting = threading.Event()
    world.at(START + timedelta(minutes=11))
    deadline = time.monotonic() + 5
    while not world.one()["runs"][0]["run_id"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert world.one()["runs"][0]["status"] == "waiting_approval"
    with pytest.raises(st.ScheduledTaskError):
        world.tasks.run_now("Resumo")
    world.at(START + timedelta(minutes=22))
    assert len(world.calls) == 1 and world.one()["runs"][0]["status"] == "skipped"
    world.waiting.set()
    assert world.settled()["runs"][1]["status"] == "completed"


def test_failures_hide_details_pause_after_the_limit_and_do_not_stop_others(world):
    world.create(schedule="every 1h")
    world.create(name="Outra", schedule="every 1h")
    world.outcome = RuntimeError("segredo interno")
    for hour in range(1, st.MAX_FAILURES + 1):
        world.at(START + timedelta(hours=hour, seconds=5 * hour))
        world.settled()
    tasks = world.tasks.list()["tasks"]
    assert [t["status"] for t in tasks] == ["paused", "paused"] and "falhas seguidas" in tasks[0]["paused_reason"]
    assert all(t["fail_count"] == st.MAX_FAILURES for t in tasks)
    assert "segredo" not in str(tasks)
    world.outcome = McpToolFailure("motivo claro")
    assert world.tasks.resume("Resumo")["paused_reason"] == ""
    world.tasks.run_now("Resumo")
    world.settled()
    assert next(t for t in world.tasks.list()["tasks"] if t["name"] == "Resumo")["runs"][0]["error"] == "motivo claro"


def test_kill_switch_pause_and_restart(world):
    world.create()
    world.killed = True
    world.at(START + timedelta(hours=1, seconds=5))
    with pytest.raises(st.ScheduledTaskError):
        world.tasks.run_now("Resumo")
    world.killed = False
    world.tasks.pause("Resumo")
    world.tasks.tick()
    assert not world.calls and world.one()["next_run_at"] == ""
    job = world.tasks._job("Resumo")
    world.tasks._store.create_run(job_id=job.job_id, due_at=START.isoformat(), status="running")
    world.tasks = world.open()
    world.tasks.start()
    try:
        assert world.one()["runs"][0]["status"] == "failed" and "reiniciou" in world.one()["runs"][0]["error"]
        assert world.tasks.list()["active"]
    finally:
        world.tasks.stop()


@pytest.mark.parametrize("change", [
    {"name": ""}, {"prompt": " "}, {"schedule": "amanhã"}, {"schedule": "every 1m"}, {"schedule": "cron: * * * * *"},
    {"schedule": "at 2020-01-01T10:00"}, {"project": "nada"}, {"tz": "Lua/Base"}, {"schedule": "weekly xxx 09:00"},
])
def test_bad_requests_are_refused(world, change):
    with pytest.raises(st.ScheduledTaskError):
        world.create(**change)
    assert world.tasks.list()["tasks"] == []


def test_name_is_unique_and_a_scheduled_run_cannot_schedule(world, tmp_path):
    from bauer.tool_router import ToolError, ToolRouter

    world.create(name="Bom dia")
    with pytest.raises(st.ScheduledTaskError):
        world.create(name="bom  DIA")
    token = st.IN_SCHEDULED_RUN.set(True)
    try:
        with pytest.raises(st.ScheduledTaskError):
            world.create(name="Outra")
        router = ToolRouter(tmp_path / "ws")
        router._scheduled_tasks = world.tasks
        with pytest.raises(ToolError, match="Faça o pedido"):
            router._cronjob({"action": "list"})
    finally:
        st.IN_SCHEDULED_RUN.reset(token)
    world.tasks.delete("Bom dia")
    assert world.tasks.list()["tasks"] == []


def test_once_runs_and_ends(world):
    world.create(schedule="at 2027-01-04T08:30")
    world.at(START + timedelta(minutes=31))
    task = world.settled()
    assert (task["status"], task["next_run_at"], len(world.calls)) == ("completed", "", 1)
    with pytest.raises(st.ScheduledTaskError):
        world.tasks.resume("Resumo")


def test_schedule_follows_the_clock_across_daylight_saving():
    ny = parse_schedule("daily 09:00", timezone_name="America/New_York")
    assert next_run_after(ny, after="2027-03-13T15:00:00+00:00") == "2027-03-14T13:00:00+00:00"
    assert next_run_after(ny, after="2027-03-12T15:00:00+00:00") == "2027-03-13T14:00:00+00:00"
    weekly = parse_schedule("weekly fri,mon 22:00", timezone_name=SP)
    assert next_run_after(weekly, after=START) == "2027-01-05T01:00:00+00:00"
    assert next_run_after(weekly, after="2027-01-05T01:00:00+00:00") == "2027-01-09T01:00:00+00:00"
    assert next_run_after(parse_schedule("cron: 0 9 * * *", timezone_name=SP), after=START) == "2027-01-04T12:00:00+00:00"
    assert parse_schedule("daily 09:00") == {"type": "daily", "hour": 9, "minute": 0}


def test_chat_tool_creates_the_task_the_panel_shows(world, tmp_path):
    from bauer.tool_router import ToolError, ToolRouter

    router = ToolRouter(tmp_path / "ws")
    args = {"action": "create", "name": "Manhã", "prompt": "resuma", "schedule": "daily 09:00"}
    with pytest.raises(ToolError):
        router._cronjob(args)
    router._scheduled_tasks = world.tasks
    assert "sem projeto" in router._cronjob(args)
    assert world.one()["name"] == "Manhã"
    assert "Manhã" in router._cronjob({"action": "list"})
    router._cronjob({"action": "pause", "name": "manhã"})
    assert world.one()["status"] == "paused"
    router._cronjob({"action": "delete", "name": "Manhã"})
    assert world.tasks.list()["tasks"] == []


def test_panel_api(world):
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from bauer.desktop_api import build_desktop_router

    app = FastAPI()
    app.include_router(build_desktop_router(scheduled_tasks=world.tasks, runtime_root=world.root))
    client = TestClient(app)
    body = {"name": "Resumo", "prompt": "x", "schedule": "daily 09:00", "timezone": SP}
    created = client.post("/api/scheduled-tasks", json=body)
    assert created.status_code == 200
    assert client.post("/api/scheduled-tasks", json=body).status_code == 400
    base = f"/api/scheduled-tasks/{created.json()['id']}"
    assert client.post(f"{base}/pause").json()["status"] == "paused"
    assert client.post(f"{base}/explode").status_code == 404
    assert client.post(f"{base}/run").status_code == 200
    world.settled()
    assert client.get("/api/scheduled-tasks").json()["tasks"][0]["runs"][0]["status"] == "completed"
    assert client.delete(base).status_code == 200 and client.delete(base).status_code == 400


pytest.importorskip("agno")
from tests.test_approval_chat_e2e import environment, pending  # noqa: E402,F401 - fixture


@pytest.mark.parametrize("environment", ["audit"], indirect=True)  # noqa: F811
def test_real_turn_waits_for_approval_and_stays_out_of_the_active_project(environment, tmp_path):  # noqa: F811
    from bauer import projects_registry

    _app, control, workspace, approvals, _runs = environment
    active = tmp_path / "ativo"
    active.mkdir()
    projects_registry.set_active(projects_registry.add_project(active)["id"])
    created = control.post("/api/scheduled-tasks", json={"name": "Dia", "prompt": "execute", "schedule": "daily 09:00"})
    base = f"/api/scheduled-tasks/{created.json()['id']}"
    assert control.post(f"{base}/run").status_code == 200

    def last():
        return control.get("/api/scheduled-tasks").json()["tasks"][0]["runs"][0]

    first = pending(approvals)
    assert last()["status"] == "waiting_approval" and not (workspace / "effects.txt").exists()
    assert control.post(f"/api/approvals/{first.id}/approve", json={"scope": "run"}).status_code == 200
    deadline = time.monotonic() + 15
    while last()["status"] in {"running", "waiting_approval"} and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (last()["status"], last()["answer"]) == ("completed", "duas etapas verificadas")
    assert (workspace / "effects.txt").read_text().splitlines() == ["1", "2"]
    assert not (active / "effects.txt").exists()


def test_utc_does_not_need_the_timezone_list(monkeypatch):
    import bauer.automation_store as store

    def missing(name):
        raise store.ZoneInfoNotFoundError(name)

    monkeypatch.setattr(store, "ZoneInfo", missing)
    assert next_run_after(parse_schedule("daily 09:00", timezone_name="UTC"), after=START) == "2027-01-05T09:00:00+00:00"
    with pytest.raises(ValueError):
        parse_schedule("daily 09:00", timezone_name=SP)
