"""Quadro no painel: erro aparece, card abre e as telas não se bloqueiam."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bauer import desktop_api
from bauer.workspace_manager_factory import get_workspace_manager


@pytest.fixture
def board(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    app = FastAPI()

    def resolve(pid):
        if pid == "nao-existe":
            raise KeyError(pid)
        return workspace

    app.include_router(desktop_api.build_desktop_router(
        get_workspace=lambda: workspace, resolve_project_workspace=resolve, runtime_root=tmp_path / "rt"))
    return TestClient(app), get_workspace_manager(workspace), workspace


def test_revision_changes_only_when_the_board_changes(board):
    client, wm, _ = board
    task = wm.add_task("Escrever teste", status="TODO")
    first = client.get("/api/kanban").json()
    assert first["revision"] == client.get("/api/kanban").json()["revision"]
    wm.add_task_comment(task.id, "andamento")
    second = client.get("/api/kanban").json()
    assert second["revision"] != first["revision"] and second["columns"]["TODO"][0]["comments"] == 1
    wm.update_task_status(task.id, "DONE")
    done = client.get("/api/kanban").json()["columns"]["DONE"][0]
    assert done["id"] == task.id and done["moved_at"]


def test_unreadable_board_is_an_error_not_an_empty_board(board, monkeypatch):
    client, _, _ = board

    def broken(*args, **kwargs):
        raise OSError("disco")

    monkeypatch.setattr("bauer.workspace_manager_factory.get_workspace_manager", broken)
    answer = client.get("/api/kanban")
    assert answer.status_code == 503 and "disco" not in answer.text


def test_unknown_project_never_shows_another_board(board):
    client, wm, _ = board
    wm.add_task("de outro projeto")
    assert client.get("/api/kanban?project_id=nao-existe").status_code == 404


def test_card_opens_with_comments_history_and_no_secrets(board):
    client, wm, _ = board
    task = wm.add_task("Publicar", description="Passo um\nPasso dois")
    wm.add_task_comment(task.id, "use sk-abcdefghijklmnopqrstuvwx", "bauer")
    wm.update_task_status(task.id, "BLOCKED")
    card = client.get(f"/api/kanban/{task.id}").json()
    assert card["description"] == "Passo um\nPasso dois" and card["status"] == "BLOCKED"
    assert card["comments"][0]["author"] == "bauer" and card["comments"][0]["at"]
    assert "abcdefghijklmnopqrstuvwx" not in str(card)
    assert any(event["to"] == "BLOCKED" for event in card["events"])
    assert client.get("/api/kanban/999").status_code == 404


def test_looking_at_a_card_writes_nothing_in_the_project(board):
    client, _, workspace = board
    (workspace / "TASKS.md").write_text("# Tasks\n\n---\n\n## [TODO] Só olhar\nid: 001\n\n---\n", encoding="utf-8")
    before = sorted(p.name for p in workspace.iterdir())
    assert client.get("/api/kanban/001").json()["events"] == []
    assert sorted(p.name for p in workspace.iterdir()) == before


def test_open_panel_does_not_use_up_the_quota_of_requests(tmp_path: Path, monkeypatch):
    from bauer import server
    from tests import test_web_auth_http as web

    original = server.create_app
    monkeypatch.setattr(web, "create_app", lambda **kw: original(**{**kw, "rate_limit_requests": 3}))
    client = web._client(tmp_path)
    assert web._setup(client).status_code == 201
    assert {client.get("/auth/state").status_code for _ in range(20)} == {200}
    assert client.post("/auth/logout", headers={"X-CSRF-Token": client.cookies["bauer_csrf"]}).status_code == 200
    # Sem login, e com cookie inventado, vale a cota comum.
    client.cookies.set("bauer_session", "inventado")
    assert 429 in {client.get("/health").status_code for _ in range(6)}
