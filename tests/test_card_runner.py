"""Arrastar um card: executa uma vez, um por projeto, e sempre termina com um desfecho."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bauer import card_runner as cr, desktop_api
from bauer.card_edit import CardBusy
from bauer.card_runner import Backend, CardBoard, CardOutcome, CardRunner
from bauer.kanban_view import board_view
from bauer.workspace_manager import WorkspaceManager
from bauer.workspace_manager_factory import get_workspace_manager

LONG = "Trocar o texto do botão. " * 12
DETAIL = "### Passos\n1. Mudar app.py\n\n### Pronto quando\n- abre\n\n### Dúvidas\n{}"
DONE = CardOutcome("completed", "Mudei o botão.\nRESULTADO: CONCLUÍDO")


class Agent:
    """Motor de mentira: devolve o combinado e guarda o que recebeu."""

    def __init__(self):
        self.turns, self.cancelled, self.answers = [], [], []
        self.reviewed, self.reviews = [], []  # a conferência é outro agente
        self.gate = threading.Event()
        self.gate.set()

    def run(self, turn):
        if turn.instructions == cr.REVIEW_INSTRUCTIONS:
            self.reviewed.append(turn)
            return self.reviews.pop(0) if self.reviews else CardOutcome("completed", "Tudo certo.\nCONFERÊNCIA: APROVADO")
        self.turns.append(turn)
        turn.on_run(f"run-{len(self.turns)}")
        turn.on_activity("Lendo arquivos")
        while not self.gate.wait(0.01):
            if turn.stop.is_set():
                return CardOutcome("failed", "cancelado")
        answer = self.answers.pop(0) if self.answers else DONE
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture(params=["markdown", "sqlite"])
def setup(request, tmp_path, monkeypatch):
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BAUER_TASK_BACKEND", request.param)
    monkeypatch.delenv("BAUER_KANBAN_BOARD", raising=False)
    monkeypatch.setattr(cr, "_RETRY_S", 0.02)
    workspace = tmp_path / "ws"
    wm = get_workspace_manager(workspace)
    wm.init_project("Projeto")
    agent = Agent()
    runner = CardRunner(Backend(agent.run, agent.cancelled.append, lambda _session: "- write_file app.py: concluída."))
    yield SimpleNamespace(ws=workspace, wm=wm, agent=agent, runner=runner)
    agent.gate.set()
    runner.close()
    until(lambda: not runner._workers)


def until(check, seconds=10.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := check():
            return value
        time.sleep(0.01)
    raise AssertionError("não aconteceu a tempo")


def finished(s, task_id):
    def check():
        task = s.wm.get_task(task_id)
        return task if task.status not in {"READY", "IN_PROGRESS"} and not s.runner.state(s.ws, task_id) else None
    return until(check)


def test_card_runs_once_and_ends_done_with_a_summary(setup):
    s = setup
    task = s.wm.add_task("Botão", description=LONG, status="TODO")
    s.wm.add_task_comment(task.id, "use azul", "usuario")
    s.runner.request(s.ws, task.id, seen="TODO")
    done = finished(s, task.id)
    assert done.status == "DONE" and not done.metadata.get("claim_id") and not done.metadata.get("queued_at")
    assert done.comments[-1]["text"] == "Mudei o botão."
    assert len(s.agent.turns) == 1 and not s.agent.turns[0].reading
    assert "use azul" in s.agent.turns[0].prompt and "write_file app.py" in s.agent.turns[0].prompt
    run = CardBoard(s.ws).store.latest_run_for_task(task.id)
    assert (run.status, run.summary) == ("succeeded", "Mudei o botão.")


def test_many_requests_at_once_still_run_the_card_once(setup):
    s = setup
    s.agent.gate.clear()
    task = s.wm.add_task("Um", description=LONG, status="TODO")
    refused = []

    def ask():
        try:
            CardRunner(Backend(s.agent.run, lambda _r: None, lambda _s: "")).request(s.ws, task.id)
        except CardBusy:
            refused.append(1)

    threads = [threading.Thread(target=ask) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    until(lambda: s.agent.turns)
    time.sleep(0.2)
    s.agent.gate.set()
    until(lambda: s.wm.get_task(task.id).status == "DONE")
    time.sleep(0.2)
    assert len(s.agent.turns) == 1


def test_second_card_waits_in_line_and_can_leave_it(setup):
    s = setup
    s.agent.gate.clear()
    first, second, third = (s.wm.add_task(name, description=LONG, status="TODO") for name in ("Um", "Dois", "Três"))
    s.runner.request(s.ws, first.id)
    until(lambda: s.runner.state(s.ws, first.id).get("activity") == "Lendo arquivos")
    s.runner.request(s.ws, second.id)
    s.runner.request(s.ws, third.id)
    board = board_view(s.wm.list_tasks(), s.ws, lambda task_id: s.runner.state(s.ws, task_id))
    assert [card["queued"] for card in board["columns"]["READY"]] == [True, True]
    assert board["columns"]["IN_PROGRESS"][0]["live"]["activity"] == "Lendo arquivos"
    s.runner.stop(s.ws, third.id)
    assert s.wm.get_task(third.id).status == "TODO"
    with pytest.raises(CardBusy):
        CardBoard(s.ws).move(first.id, "DONE", seen="IN_PROGRESS")
    s.agent.gate.set()
    assert finished(s, first.id).status == finished(s, second.id).status == "DONE"
    assert len(s.agent.turns) == 2


def test_stop_blocks_the_card_and_cancels_the_run(setup):
    s = setup
    s.agent.gate.clear()
    task = s.wm.add_task("Um", description=LONG, status="TODO")
    s.runner.request(s.ws, task.id)
    until(lambda: s.runner.state(s.ws, task.id).get("run_id"))
    s.runner.stop(s.ws, task.id)
    stopped = finished(s, task.id)
    assert stopped.status == "BLOCKED" and stopped.metadata["last_error"] == cr.STOPPED
    assert s.agent.cancelled == ["run-1"]
    with pytest.raises(CardBusy):
        s.runner.stop(s.ws, task.id)


def test_poor_card_is_detailed_first_and_questions_wait_for_an_answer(setup):
    s = setup
    task = s.wm.add_task("Cupom", status="TODO")
    s.agent.answers = [CardOutcome("completed", DETAIL.format("1. Qual a validade?"))]
    s.runner.request(s.ws, task.id)
    blocked = finished(s, task.id)
    assert blocked.status == "BLOCKED" and "Qual a validade?" in blocked.metadata["last_error"]
    assert "Mudar app.py" in blocked.description and [t.reading for t in s.agent.turns] == [True]
    s.wm.add_task_comment(task.id, "30 dias", "usuario")
    s.runner.request(s.ws, task.id, seen="BLOCKED")
    assert finished(s, task.id).status == "DONE"
    assert [t.reading for t in s.agent.turns] == [True, False] and "30 dias" in s.agent.turns[1].prompt


def test_model_that_stops_answering_continues_and_then_gives_up(setup, monkeypatch):
    s = setup
    monkeypatch.setattr(cr, "_MODEL_RETRIES_S", (0.01, 0.01))
    down = CardOutcome("unavailable", "Request timed out.")
    task = s.wm.add_task("Um", description=LONG, status="TODO")
    s.agent.answers = [down, DONE]
    s.runner.request(s.ws, task.id)
    assert finished(s, task.id).status == "DONE" and len(s.agent.turns) == 2
    assert s.agent.turns[0].used is s.agent.turns[1].used  # o limite do card é um só
    s.agent.answers = [down, down, down, DONE]
    s.runner.request(s.ws, task.id)
    until(lambda: s.wm.get_task(task.id).status == "FAILED")
    assert len(s.agent.turns) == 5 and "3 vezes" in s.wm.get_task(task.id).metadata["last_error"]


def test_agent_that_stops_without_a_verdict_is_asked_once_more(setup):
    s = setup
    vague = CardOutcome("completed", '{"path": "d.txt"}')
    task = s.wm.add_task("Um", description=LONG, status="TODO")
    s.agent.answers = [vague, DONE]
    s.runner.request(s.ws, task.id)
    assert finished(s, task.id).status == "DONE" and "d.txt" in s.agent.turns[1].prompt
    s.agent.answers = [vague, vague, DONE]
    s.runner.request(s.ws, task.id)
    until(lambda: s.wm.get_task(task.id).status == "BLOCKED")
    assert len(s.agent.turns) == 4


def test_poor_card_without_questions_goes_straight_on(setup):
    s = setup
    task = s.wm.add_task("Cupom", status="TODO")
    s.agent.answers = [CardOutcome("completed", DETAIL.format("- Nenhuma."))]
    s.runner.request(s.ws, task.id)
    assert finished(s, task.id).status == "DONE" and len(s.agent.turns) == 2


@pytest.mark.parametrize("answer,status,text", [
    (CardOutcome("completed", "Falta a cor.\n**RESULTADO: PRECISO DE VOCÊ**"), "BLOCKED", "Falta a cor."),
    (CardOutcome("completed", "Acho que deu."), "BLOCKED", "sem confirmar"),
    (CardOutcome("approval", "rodar npm install"), "BLOCKED", "npm install"),
    (CardOutcome("denied", "apagar pasta"), "BLOCKED", "Você negou"),
    (CardOutcome("limit", "60 minutos"), "BLOCKED", "60 minutos"),
    (CardOutcome("failed", "modelo fora do ar"), "FAILED", "modelo fora do ar"),
    (RuntimeError("quebrou"), "FAILED", "quebrou"),
])
def test_every_ending_leaves_a_reason_on_the_card(tmp_path, monkeypatch, answer, status, text):
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    wm = WorkspaceManager(tmp_path / "ws")
    wm.init_project("P")
    agent = Agent()
    agent.answers = [answer, answer]  # sem resultado, ele insiste uma vez
    s = SimpleNamespace(ws=tmp_path / "ws", wm=wm, agent=agent,
                        runner=CardRunner(Backend(agent.run, lambda _r: None, lambda _s: "")))
    task = wm.add_task("Um", description=LONG, status="TODO")
    s.runner.request(s.ws, task.id)
    ended = finished(s, task.id)
    assert ended.status == status and text in ended.metadata["last_error"] and not ended.metadata.get("claim_id")


def test_restart_releases_the_cut_card_and_keeps_the_line(setup):
    s = setup
    cut, waiting = (s.wm.add_task(name, description=LONG, status="TODO") for name in ("Cortado", "Fila"))
    board = CardBoard(s.ws)
    board.enqueue(cut.id, seen="")
    assert board.claim(cut.id).status == "IN_PROGRESS"  # o processo morre aqui
    board.enqueue(waiting.id, seen="")
    assert board.claim(waiting.id) is None
    s.runner.recover([s.ws, s.ws, s.ws / "nao-existe"])
    assert finished(s, waiting.id).status == "DONE"
    released = s.wm.get_task(cut.id)
    assert released.status == "BLOCKED" and released.metadata["last_error"] == cr.RESTARTED
    assert len(s.agent.turns) == 1


def test_card_changed_by_someone_else_keeps_that_decision(setup):
    s = setup
    s.agent.gate.clear()
    task = s.wm.add_task("Um", description=LONG, status="TODO")
    s.runner.request(s.ws, task.id)
    until(lambda: s.agent.turns)
    s.wm.update_task_status(task.id, "TODO")  # o chat devolveu o card no meio
    s.agent.gate.set()
    until(lambda: not s.runner.state(s.ws, task.id))
    assert s.wm.get_task(task.id).status == "TODO"


def test_refuses_dependency_autopilot_and_stale_screen(setup):
    s = setup
    parent = s.wm.add_task("Antes", description=LONG, status="TODO")
    child = s.wm.add_task("Depois", description=LONG, status="TODO", parent_id=parent.id)
    with pytest.raises(CardBusy, match="depende"):
        s.runner.request(s.ws, child.id)
    s.wm.update_task_metadata(parent.id, metadata={"goal_id": "g1"})
    with pytest.raises(CardBusy, match="autopilot"):
        s.runner.request(s.ws, parent.id)
    with pytest.raises(CardBusy, match="mudou de coluna"):
        CardBoard(s.ws).move(parent.id, "DONE", seen="BLOCKED")
    assert s.wm.get_task(child.id).status == "TODO" and s.agent.turns == []


def test_panel_moves_runs_answers_and_continues_with_the_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    wm = WorkspaceManager(ws)
    wm.init_project("P")
    agent = Agent()
    records = []
    approvals = SimpleNamespace(list=lambda: records, get=lambda wanted: next((r for r in records if r.id == wanted), None))
    app = FastAPI()
    app.include_router(desktop_api.build_desktop_router(
        get_workspace=lambda: ws, runtime_root=tmp_path / "rt", approvals=approvals,
        card_runner=CardRunner(Backend(agent.run, lambda _r: None, lambda _s: ""))))
    client = TestClient(app)
    task = wm.add_task("Um", description=LONG, status="TODO")
    url = f"/api/kanban/{task.id}"

    def ended():
        return until(lambda: (c := client.get(url).json()) and not c["live"] and not c["queued"] and c)

    assert client.post(f"{url}/move", json={"to": "DONE", "from": "TODO"}).json()["status"] == "DONE"
    assert agent.turns == []  # soltar em Concluída não chama o agente
    assert client.post(f"{url}/move", json={"to": "TODO", "from": "TODO"}).status_code == 409
    assert client.post(f"{url}/move", json={"to": "FAILED", "from": "DONE"}).status_code == 400
    agent.answers = [CardOutcome("approval", "npm install")]
    assert client.post(f"{url}/move", json={"to": "IN_PROGRESS", "from": "DONE"}).status_code == 200
    assert ended()["status"] == "BLOCKED"
    other = SimpleNamespace(id="a0", session_id="card-outro", run_id="r", status="expired", operation="shell.execute",
                            tool_name="run_command", payload={}, payload_digest="x", reason="", created_at="9999")
    records += [other, SimpleNamespace(**{**vars(other), "id": "a1", "session_id": cr.session_of(ws, task.id),
                                          "payload": {"command": "npm install"}, "payload_digest": "d1"})]
    shown = client.get(url).json()["approval"]
    assert shown["id"] == "a1" and "npm install" in shown["action"]
    assert client.post(f"{url}/run", json={"approval_id": "a0"}).status_code == 409
    assert client.post(f"{url}/run", json={"approval_id": "a1", "answer": "pode"}).status_code == 202
    assert ended()["status"] == "DONE"
    assert agent.turns[-1].grant == {"operation": "shell.execute", "tool_name": "run_command", "payload_digest": "d1"}
    assert "pode" in agent.turns[-1].prompt and '"npm install"' in agent.turns[-1].prompt
    # Uma execução nova que parou por outro motivo não oferece o pedido antigo.
    records[-1].created_at = "2000"
    agent.answers = [CardOutcome("completed", "Falta a cor.\nRESULTADO: PRECISO DE VOCÊ")]
    client.post(f"{url}/run", json={})
    assert until(lambda: agent.turns[2:]) and ended()["approval"] is None


def test_late_approval_is_worth_one_identical_call():
    from bauer import tool_router as tr
    from bauer.core.policy.approvals import _payload_digest

    call = {"operation": "shell.execute", "tool_name": "run_command", "payload_digest": _payload_digest({"command": "npm install"})}
    with tr.card_approvals(600, call):
        assert not tr._use_approved_call("shell.execute", "run_command", {"command": "npm install x"})
        assert not tr._use_approved_call("fs.delete", "run_command", {"command": "npm install"})
        assert tr._use_approved_call("shell.execute", "run_command", {"command": "npm install"})
        assert not tr._use_approved_call("shell.execute", "run_command", {"command": "npm install"})
    assert not tr._use_approved_call("shell.execute", "run_command", {"command": "npm install"})
