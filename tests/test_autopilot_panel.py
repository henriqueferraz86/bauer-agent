"""Plano 071, etapa 6: o autopilot pelo painel. Nada chega à pasta do projeto sem revisão."""

from __future__ import annotations

import hashlib
import json
import os
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bauer import autopilot_panel as ap
from bauer import autopilot_run as ar
from bauer import desktop_api
from bauer import projects_registry as pr

RUN = "20270101-120000-abcdef"


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "_DEFAULT_REGISTRY", tmp_path / "projects.json")
    folder = tmp_path / "projeto"
    (folder / "src").mkdir(parents=True)
    (folder / "src/a.py").write_bytes(b"um\ndois\n")
    (folder / "velho.txt").write_bytes(b"velho\n")
    return folder


@pytest.fixture
def client(project, tmp_path):
    (tmp_path / "config.yaml").write_text("model: {provider: openrouter, name: a/b}\n", encoding="utf-8")
    panel = ap.AutopilotPanel(tmp_path / "rt", lambda: tmp_path / "config.yaml")
    app = FastAPI()
    app.include_router(desktop_api.build_desktop_router(
        get_workspace=lambda: project, get_config_path=lambda: tmp_path / "config.yaml", runtime_root=tmp_path / "rt", autopilot=panel))
    client = TestClient(app)
    client.panel, client.pid = panel, pr.add_project(project)["id"]
    return client


def _store(tmp_path, project, run_id=RUN, **extra):
    """Uma execução terminada: mudou um arquivo, criou outro e apagou um terceiro."""
    folder = tmp_path / "rt/autopilot-runs" / run_id
    for name, data in {"src/a.py": b"um\nDOIS\n", "novo/b.py": b"novo\n"}.items():
        (folder / "resultado" / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / "resultado" / name).write_bytes(data)
    base = {name: hashlib.sha256((project / name).read_bytes()).hexdigest() for name in ("src/a.py", "velho.txt")}
    (folder / "base.json").write_text(json.dumps(base), encoding="utf-8")
    record = {"id": run_id, "project": str(project.resolve()), "goal": "melhorar", "status": "completed", "started_at": 1.0,
              "changes": {"added": ["novo/b.py"], "modified": ["src/a.py"], "deleted": ["velho.txt"]}, "usage": {"requests": 2}, **extra}
    (folder / "run.json").write_text(json.dumps(record), encoding="utf-8")
    return folder


ALL = ["novo/b.py", "src/a.py", "velho.txt"]


def test_review_then_apply_changes_only_what_was_chosen(client, project, tmp_path):
    _store(tmp_path, project)
    shown = client.get(f"/api/projects/{client.pid}/autopilot").json()
    assert shown["runs"][0]["review"] == "pending" and [f["path"] for f in shown["runs"][0]["files"]] == ALL
    diff = client.get(f"/api/autopilot/{RUN}/diff", params={"path": "src/a.py"}).json()
    assert diff["lines"][1:] == [" um", "-dois", "+DOIS"]
    answer = client.post(f"/api/autopilot/{RUN}/apply", json={"files": ["src/a.py"]}).json()
    assert (project / "src/a.py").read_bytes() == b"um\nDOIS\n"
    assert (project / "velho.txt").exists() and not (project / "novo").exists()
    assert answer["review"] == "pending" and answer["applied"] == ["src/a.py"]
    # Depois de aplicar, a comparação continua contra o que havia antes.
    assert client.get(f"/api/autopilot/{RUN}/diff", params={"path": "src/a.py"}).json()["lines"] == diff["lines"]
    done = client.post(f"/api/autopilot/{RUN}/apply", json={"files": ["novo/b.py", "velho.txt"]}).json()
    assert done["review"] == "applied" and (project / "novo/b.py").read_bytes() == b"novo\n" and not (project / "velho.txt").exists()
    assert client.post(f"/api/autopilot/{RUN}/apply", json={"files": ["src/a.py"]}).status_code == 409


def test_project_changed_meanwhile_is_told_and_nothing_is_written(client, project, tmp_path):
    _store(tmp_path, project)
    (project / "src/a.py").write_bytes(b"minha mudanca\n")
    (project / "novo").mkdir()
    (project / "novo/b.py").write_bytes(b"ja criei\n")
    assert client.get(f"/api/autopilot/{RUN}").json()["conflicts"] == ["novo/b.py", "src/a.py"]
    answer = client.post(f"/api/autopilot/{RUN}/apply", json={"files": ALL})
    assert answer.status_code == 409 and "mudou" in answer.json()["detail"] and "src/a.py" in answer.json()["detail"]
    assert (project / "src/a.py").read_bytes() == b"minha mudanca\n" and (project / "velho.txt").exists()
    assert client.post(f"/api/autopilot/{RUN}/apply", json={"files": ["velho.txt"]}).status_code == 200


def test_failed_write_puts_everything_back(client, project, tmp_path, monkeypatch):
    _store(tmp_path, project)
    real, calls = ap._put, []

    def put(root, name, data):
        calls.append(name)
        if calls == ["novo/b.py", "src/a.py"]:
            raise OSError("disco cheio")
        real(root, name, data)

    monkeypatch.setattr(ap, "_put", put)
    answer = client.post(f"/api/autopilot/{RUN}/apply", json={"files": ALL})
    assert answer.status_code == 409 and "voltou ao que era" in answer.json()["detail"]
    assert (project / "src/a.py").read_bytes() == b"um\ndois\n" and not (project / "novo/b.py").exists()
    assert client.get(f"/api/autopilot/{RUN}").json()["review"] == "pending"


def test_incomplete_result_is_never_taken_for_a_deletion(client, project, tmp_path):
    folder = _store(tmp_path, project)
    (folder / "resultado/src/a.py").unlink()
    assert client.post(f"/api/autopilot/{RUN}/apply", json={"files": ["src/a.py"]}).status_code == 409
    (folder / "base.json").unlink()
    assert client.post(f"/api/autopilot/{RUN}/apply", json={"files": ["velho.txt"]}).status_code == 409
    assert (project / "src/a.py").exists() and (project / "velho.txt").exists()


def test_discard_drops_the_result_and_keeps_the_project(client, project, tmp_path):
    folder = _store(tmp_path, project)
    answer = client.post(f"/api/autopilot/{RUN}/discard").json()
    assert answer["review"] == "discarded" and not (folder / "resultado/src/a.py").exists()
    assert (project / "src/a.py").read_bytes() == b"um\ndois\n"
    assert client.post(f"/api/autopilot/{RUN}/apply", json={"files": ["src/a.py"]}).status_code == 409
    gone = client.get(f"/api/autopilot/{RUN}/diff", params={"path": "src/a.py"}).json()
    assert gone["lines"] == [] and "guardado" in gone["note"]


def test_running_work_cannot_be_applied_or_discarded(client, project, tmp_path):
    _store(tmp_path, project, status="running", usage={"requests": 1, "last_tool": "run_command"})
    shown = client.get(f"/api/autopilot/{RUN}").json()
    assert shown["review"] == "running" and shown["activity"] and "last_tool" not in shown["usage"]
    for action, body in (("apply", {"files": ["src/a.py"]}), ("discard", None)):
        assert client.post(f"/api/autopilot/{RUN}/{action}", json=body).status_code == 409
    assert client.post(f"/api/autopilot/{RUN}/stop").status_code == 200
    assert (tmp_path / "rt/autopilot-runs" / RUN / "parar").exists()
    assert client.get(f"/api/projects/{client.pid}/autopilot").json()["runs"][0]["stopping"] is True


@pytest.mark.parametrize("name", ["../fora", "/etc/x", "a/../../b", "c:/x", "a\\..\\b"])
def test_path_outside_the_project_is_refused(tmp_path, name):
    with pytest.raises(ar.AutopilotRunError):
        ap._inside(tmp_path, name)


def test_link_in_the_project_does_not_lead_the_write_outside(client, project, tmp_path):
    _store(tmp_path, project)
    outside = tmp_path / "fora"
    outside.mkdir()
    try:
        (project / "novo").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("sem permissão para atalhos")
    assert client.post(f"/api/autopilot/{RUN}/apply", json={"files": ["novo/b.py"]}).status_code == 409
    assert not list(outside.iterdir())


def test_unknown_run_file_or_project(client, project, tmp_path):
    _store(tmp_path, project)
    assert client.get("/api/autopilot/nada").status_code == 404
    assert client.get(f"/api/autopilot/{RUN}/diff", params={"path": "segredo"}).status_code == 404
    assert client.get("/api/projects/nada/autopilot").status_code == 404
    (tmp_path / "rt/autopilot-runs" / RUN / "resultado/src/a.py").write_bytes(b"\0\1")
    assert "binário" in client.get(f"/api/autopilot/{RUN}/diff", params={"path": "src/a.py"}).json()["note"]


@pytest.fixture
def started(monkeypatch):
    """Troca a execução de verdade por uma que só registra a ordem."""
    seen = []

    class Run:
        def __init__(self, order, *, image, root, should_stop, engine):
            self.order, self.id = order, RUN
            self.folder = root / "autopilot-runs" / RUN

        def prepare(self):
            self.folder.mkdir(parents=True)
            ar.write_record(self.folder, {"id": RUN, "project": str(self.order.project), "goal": self.order.goal, "status": "running"})

        def execute(self):
            seen.append(self.order)

    monkeypatch.setattr(ap, "ProjectRun", Run)
    monkeypatch.setattr(ap, "current_image", lambda: "bauer:x")
    monkeypatch.setattr(ap, "model_accounts", lambda config, wanted, minutes: [{"model": item} for item in wanted])
    return seen


ORDER = {"goal": "testar", "main": "chatgpt:gpt-x", "reserve": "openrouter:a/b", "minutes": 5, "max_cost_usd": 0.2, "max_requests": 9}


def test_start_answers_at_once_and_second_one_is_refused(client, project, started):
    (project / ".env").write_text("X=1")
    (project / ".env.example").write_text("X=")
    answer = client.post(f"/api/projects/{client.pid}/autopilot", json=ORDER)
    assert answer.status_code == 201 and answer.json()["status"] == "running"
    for _ in range(100):
        if started:
            break
        time.sleep(0.02)
    order = started[0]
    assert (order.minutes, order.max_cost_usd, order.max_requests, [m["model"] for m in order.models]) == (5, 0.2, 9, ["chatgpt:gpt-x", "openrouter:a/b"])
    assert client.post(f"/api/projects/{client.pid}/autopilot", json=ORDER).status_code == 409
    assert client.get(f"/api/projects/{client.pid}/autopilot").json()["secrets"] == [".env"]


@pytest.mark.parametrize("change", [
    {"main": ""}, {"main": "gpt-x"}, {"main": "outra:x"}, {"goal": " "}, {"minutes": 1.5}, {"minutes": 999}, {"minutes": True},
    {"max_cost_usd": 21}, {"max_cost_usd": 0}, {"max_requests": 501}, {"max_requests": "9"}, {"check": "x" * 501},
])
def test_bad_order_is_refused_without_a_trace(client, tmp_path, started, change):
    assert client.post(f"/api/projects/{client.pid}/autopilot", json={**ORDER, **change}).status_code == 400
    assert not started and not (tmp_path / "rt/autopilot-runs").exists()


def test_kill_switch_keeps_it_off(client, started):
    client.panel._blocked = lambda: True
    assert client.post(f"/api/projects/{client.pid}/autopilot", json=ORDER).status_code == 409 and not started


def test_old_reviewed_runs_go_away_but_waiting_ones_stay(client, project, tmp_path):
    for number in range(23):
        _store(tmp_path, project, f"20270101-1200{number:02d}-abcdef", started_at=float(number), discarded=number != 0)
    client.panel._prune(project)
    left = sorted(os.listdir(tmp_path / "rt/autopilot-runs"))
    assert len(left) == 21 and left[0].startswith("20270101-120000")


def test_text_from_the_container_is_masked(client, project, tmp_path):
    key = "sk-or-" + "v1-" + "a" * 48
    _store(tmp_path, project, reason=f"chave {key}", tasks=[{"id": "1", "title": key, "status": "DONE"}])
    assert key not in client.get(f"/api/autopilot/{RUN}").text


def test_model_options_put_the_subscription_first(monkeypatch):
    token = SimpleNamespace(access_token="t", api_key=None, extra={})
    monkeypatch.setattr("bauer.auth.AuthManager", lambda: SimpleNamespace(store=SimpleNamespace(load=lambda name: token)))
    monkeypatch.setattr("bauer.chatgpt_backend.discover_models", lambda *a: ["gpt-x"])
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    found = ap.model_options(SimpleNamespace(model=SimpleNamespace(provider="openrouter", name="a/b"), openrouter=None))
    assert found == {"chatgpt": {"ready": True, "models": ["gpt-x"]}, "openrouter": {"ready": True, "models": ["a/b"]}}


def test_error_in_plain_words():
    from bauer.autopilot_worker import plain_error

    assert plain_error("loop parou: objetivo_pendente") == "o agente parou sem cumprir a meta"
    assert "repetindo" in plain_error("│ loop de tool calls\n│ repetidas detectado │")
    assert plain_error("x" * 900) == "x" * 500 and plain_error("") == ""
