"""Criar, editar, excluir, recuperar e detalhar cards sem perder nada."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bauer import card_detail, desktop_api
from bauer.card_edit import CardBusy, CardConflict, revision
from bauer.workspace_errors import WorkspaceError
from bauer.workspace_manager import WorkspaceManager
from bauer.workspace_manager_sqlite import WorkspaceManagerSqlite

TRICKY = "Contexto\n\n## [TODO] Falso card\nid: 999\npriority: low\ncomment: x | y | z\n---\n\\---\n- item\n\n## Título normal"
ANSWER = "Vou ler.\n### Passos\n1. Ajustar app.py\n\n### Pronto quando\n- abre\n\n### Dúvidas\nNenhuma"


@pytest.fixture(params=["markdown", "sqlite"])
def wm(request, tmp_path, monkeypatch):
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BAUER_KANBAN_BOARD", raising=False)
    manager = (WorkspaceManager if request.param == "markdown" else WorkspaceManagerSqlite)(tmp_path / "ws")
    manager.init_project("Projeto")
    return manager


def test_any_description_survives_and_never_becomes_part_of_the_board(wm):
    first = wm.add_task("Um", description=TRICKY, priority="high")
    second = wm.add_task("Dois")
    wm.add_task_comment(first.id, "primeiro", "bauer")
    wm.edit_task(second.id, description=TRICKY, assignee="ana")
    wm.update_task_metadata(first.id, priority="critical", metadata={"last_error": "falhou"})
    tasks = {task.id: task for task in wm.list_tasks()}
    assert set(tasks) == {first.id, second.id}
    assert tasks[first.id].description == tasks[second.id].description == TRICKY
    assert tasks[first.id].priority == "critical" and len(tasks[first.id].comments) == 1
    assert tasks[second.id].assignee == "ana" and tasks[second.id].comments == []
    # O arquivo gerado também é lido por quem usa o TASKS.md direto.
    view = WorkspaceManager(wm.workspace).list_tasks()
    assert sorted(task.id for task in view) == [first.id, second.id]


def test_edit_changes_only_what_was_asked_and_refuses_a_stale_version(wm):
    task = wm.add_task("Antigo", description="texto", assignee="ana")
    wm.add_task_comment(task.id, "oi")
    seen = revision(wm.get_task(task.id))
    edited = wm.edit_task(task.id, title="Novo\nid: 7", expected_revision=seen)
    assert (edited.title, edited.description, edited.assignee, len(edited.comments)) == ("Novo id: 7", "texto", "ana", 1)
    with pytest.raises(CardConflict):
        wm.edit_task(task.id, description="por cima", expected_revision=seen)
    assert wm.get_task(task.id).description == "texto"
    assert wm.edit_task(task.id, description="").description == ""
    for bad in ({"title": "  "}, {"priority": "urgentissima"}):
        with pytest.raises(WorkspaceError):
            wm.edit_task(task.id, **bad)


def test_deleted_card_is_recoverable_and_its_number_is_never_reused(wm):
    keep = wm.add_task("Fica")
    gone = wm.add_task("Sai", description=TRICKY, status="BLOCKED")
    wm.add_task_comment(gone.id, "importante")
    wm.delete_task(gone.id, expected_revision=revision(wm.get_task(gone.id)))
    assert [task.id for task in wm.list_tasks()] == [keep.id]
    with pytest.raises(WorkspaceError):
        wm.get_task(gone.id)
    assert wm.add_task("Depois").id == "003"
    assert [(item["id"], item["title"], item["status"]) for item in wm.list_trash()] == [(gone.id, "Sai", "BLOCKED")]
    back = wm.restore_task(gone.id)
    assert (back.description, back.status, back.comments[0]["text"]) == (TRICKY, "BLOCKED", "importante")
    assert wm.list_trash() == [] and len(wm.list_tasks()) == 3
    with pytest.raises(WorkspaceError):
        wm.restore_task(gone.id)


def test_running_card_and_card_with_dependents_are_protected(wm):
    parent = wm.add_task("Pai")
    child = wm.add_task("Filho", parent_id=parent.id)
    with pytest.raises(CardBusy, match=child.id):
        wm.delete_task(parent.id)
    wm.update_task_metadata(child.id, metadata={"claim_id": "c1", "claim_expires": int(time.time()) + 60})
    for action in (lambda: wm.edit_task(child.id, title="x"), lambda: wm.delete_task(child.id)):
        with pytest.raises(CardBusy, match="execução"):
            action()
    wm.update_task_metadata(child.id, metadata={"claim_expires": int(time.time()) - 60})
    assert wm.edit_task(child.id, title="x").title == "x"


def test_nothing_is_lost_when_the_agent_writes_at_the_same_time(tmp_path):
    WorkspaceManager(tmp_path).init_project("Projeto")
    card = WorkspaceManager(tmp_path).add_task("Alvo")
    errors: list[Exception] = []

    def work(kind):
        manager = WorkspaceManager(tmp_path)
        try:
            for n in range(8):
                if kind == "edit":
                    manager.edit_task(card.id, description=f"versão {n}")
                elif kind == "comment":
                    manager.add_task_comment(card.id, f"nota {n}")
                else:
                    manager.restore_task(manager.delete_task(manager.add_task(f"novo {n}").id).id)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(kind,)) for kind in ("edit", "comment", "create")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert errors == []
    manager = WorkspaceManager(tmp_path)
    assert manager.get_task(card.id).description == "versão 7" and len(manager.get_task(card.id).comments) == 8
    assert len({task.id for task in manager.list_tasks()}) == len(manager.list_tasks()) == 9


# ── painel ───────────────────────────────────────────────────────────────────


@pytest.fixture
def panel(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    answers = {"run": lambda label, prompt, path: ANSWER}
    detailer = card_detail.CardDetailer(lambda *args: answers["run"](*args))
    app = FastAPI()
    app.include_router(desktop_api.build_desktop_router(
        get_workspace=lambda: workspace, runtime_root=tmp_path / "rt", card_detail=detailer))
    return TestClient(app), WorkspaceManager(workspace), answers


def _wait(client, card_id):
    for _ in range(200):
        card = client.get(f"/api/kanban/{card_id}").json()
        if card["detail"]["status"] != "running":
            return card
        time.sleep(0.02)
    raise AssertionError("detalhamento não terminou")


def test_panel_creates_edits_deletes_and_restores(panel):
    client, wm, _ = panel
    card = client.post("/api/kanban", json={"title": "Novo", "description": "a\nb", "priority": "high"}).json()
    assert card["status"] == "TODO" and card["description"] == "a\nb"  # criar não manda executar
    url = f"/api/kanban/{card['id']}"
    edited = client.put(url, json={"title": "Outro", "revision": card["revision"]}).json()
    assert edited["title"] == "Outro" and edited["priority"] == "high"
    assert client.put(url, json={"title": "Velho", "revision": card["revision"]}).status_code == 409
    assert client.put(url, json={"title": "Sem revisão"}).status_code == 409
    assert client.post(f"{url}/comments", json={"text": "oi"}).json()["comments"][0]["author"] == "usuario"
    assert client.delete(f"{url}?revision={card['revision']}").status_code == 409
    assert client.delete(f"{url}?revision={edited['revision']}").status_code == 200
    assert client.get(url).status_code == 404 and client.get("/api/kanban").json()["total"] == 0
    assert client.get("/api/kanban/trash").json()["cards"][0]["title"] == "Outro"
    assert client.post(f"/api/kanban/trash/{card['id']}/restore").json()["title"] == "Outro"
    for body in ({"title": " "}, {"title": 3}, {"title": "x" * 201}, {"title": "x", "priority": "zz"}):
        assert client.post("/api/kanban", json=body).status_code == 400
    assert client.post(f"{url}/comments", json={"text": " "}).status_code == 400


def test_saving_another_field_does_not_replace_a_hidden_secret_with_its_mask(panel):
    client, wm, _ = panel
    task = wm.add_task("Chave", description="use sk-abcdefghijklmnopqrstuvwx")
    card = client.get(f"/api/kanban/{task.id}").json()
    assert card["masked"] == ["description"] and "abcdefghijklmnopqrstuvwx" not in str(card)
    body = {"title": "Outro", "description": card["description"], "revision": card["revision"]}
    assert client.put(f"/api/kanban/{task.id}", json=body).status_code == 200
    assert wm.get_task(task.id).description == "use sk-abcdefghijklmnopqrstuvwx"


def test_detail_completes_the_card_and_keeps_what_the_person_wrote(panel):
    client, wm, answers = panel
    task = wm.add_task("Melhorar", description="Meu texto")
    assert client.post(f"/api/kanban/{task.id}/detail").json()["detail"]["status"] == "running"
    card = _wait(client, task.id)
    assert card["description"].startswith("Meu texto\n\n## Detalhamento do Bauer\n\n### Passos")
    assert "Vou ler." not in card["description"]
    answers["run"] = lambda *a: ANSWER.replace("app.py", "novo.py")
    client.post(f"/api/kanban/{task.id}/detail")
    text = _wait(client, task.id)["description"]
    assert text.count("## Detalhamento do Bauer") == 1 and "novo.py" in text and "app.py" not in text


def test_detail_never_overwrites_and_explains_failure(panel):
    client, wm, answers = panel
    task = wm.add_task("Melhorar")
    gate = threading.Event()

    def slow(*args):
        gate.wait(10)
        return ANSWER

    answers["run"] = slow
    client.post(f"/api/kanban/{task.id}/detail")
    assert client.post(f"/api/kanban/{task.id}/detail").status_code == 409
    wm.edit_task(task.id, description="mudei no meio")
    gate.set()
    card = _wait(client, task.id)
    assert card["description"] == "mudei no meio" and "Nada foi sobrescrito" in card["detail"]["error"]
    answers["run"] = lambda *a: "não sei"
    client.post(f"/api/kanban/{task.id}/detail")
    assert "critério de pronto" in _wait(client, task.id)["detail"]["error"]

    def broken(*args):
        raise RuntimeError("token sk-abcdefghijklmnopqrstuvwx")

    answers["run"] = broken
    client.post(f"/api/kanban/{task.id}/detail")
    card = _wait(client, task.id)
    assert card["detail"]["status"] == "failed" and "sk-" not in str(card["detail"])
    assert card["description"] == "mudei no meio"


def test_detail_agent_can_only_read_and_never_sees_passwords(tmp_path):
    from bauer.tool_router import ToolError, ToolRouter

    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwx\n", encoding="utf-8")
    (tmp_path / "config.py").write_text("API_KEY = 'sk-abcdefghijklmnopqrstuvwx'\nPORTA = 80\n", encoding="utf-8")
    router = card_detail.restrict_to_reading(ToolRouter(workspace=tmp_path))
    assert set(router.available_tools()) == set(card_detail.READ_TOOLS)
    assert "PORTA" in router.execute_native_call("read_file", {"path": "config.py"})
    seen = [router.execute_native_call("read_file", {"path": "config.py", "limit": 1}),
            router.execute_native_call("search_text", {"pattern": "API_KEY"})]
    assert "abcdefghijklmnopqrstuvwx" not in str(seen)
    for tool, args in (("read_file", {"path": ".env"}), ("write_file", {"path": "x", "content": "y"}),
                       ("run_command", {"command": "ls"}), ("kanban_write", {"action": "create", "title": "x"})):
        with pytest.raises(ToolError):
            router.execute_native_call(tool, args)
    assert not (tmp_path / "x").exists()


def test_detail_cut_by_a_restart_is_closed_and_not_resumed_as_chat():
    from bauer import turn_recovery

    assert "/kanban" in turn_recovery._ENDPOINTS
