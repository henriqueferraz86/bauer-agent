"""Modo automático: cards em ordem, sem clique, com limite, conferência e sem repetir."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bauer import card_runner as cr, desktop_api
from bauer.card_auto import AutoMode
from bauer.card_edit import CardBusy
from bauer.card_runner import Backend, CardBoard, CardOutcome, CardRunner
from bauer.workspace_manager_factory import get_workspace_manager
from tests.test_card_runner import DONE, LONG, Agent, finished, until

REJECTED = CardOutcome("completed", "O cupom DESC10 não existe.\nCONFERÊNCIA: REPROVADO")


@pytest.fixture(params=["markdown", "sqlite"])
def setup(request, tmp_path, monkeypatch):
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BAUER_TASK_BACKEND", request.param)
    monkeypatch.delenv("BAUER_KANBAN_BOARD", raising=False)
    monkeypatch.setattr(cr, "_RETRY_S", 0.02)
    monkeypatch.setattr(cr, "_AUTO_POLL_S", 0.02)
    workspace = tmp_path / "ws"
    wm = get_workspace_manager(workspace)
    wm.init_project("Projeto")
    s = SimpleNamespace(ws=workspace, wm=wm, agent=Agent(), paused=False, day="2026-12-30", cost=0.0, runners=[])

    def run(turn):
        out = s.agent.run(turn)
        turn.used["usd"] += min(s.cost, turn.max_usd)
        return out

    def build():
        s.auto = AutoMode(lambda: tmp_path / "home" / "auto.json", lambda: s.day)
        s.runner = CardRunner(Backend(run, s.agent.cancelled.append, lambda _s: "- run_command pytest: concluída.",
                                      paused=lambda: s.paused), s.auto)
        s.runners.append(s.runner)
        return s.runner

    s.build = build
    build()
    s.on = lambda cards=10, usd=2.0: s.runner.set_auto(workspace, on=True, max_cards=cards, max_usd=usd)
    s.view = lambda: s.runner.auto_state(workspace)
    s.ready = lambda title, **extra: wm.add_task(title, description=LONG, status="READY", metadata={"dispatch": "true"}, **extra)
    s.idle = lambda: not s.runner._workers
    yield s
    s.agent.gate.set()
    [runner.close() for runner in s.runners]
    until(lambda: not any(runner._workers for runner in s.runners))  # a gravação do último card


def test_runs_ready_cards_in_priority_order_and_leaves_the_others(setup):
    s = setup
    low, high, first = s.ready("Baixa", priority="low"), s.ready("Alta", priority="high"), s.ready("Média")
    todo = s.wm.add_task("Só anotado", description=LONG, status="TODO")
    goal = s.ready("Do autopilot")
    s.wm.update_task_metadata(goal.id, metadata={"goal_id": "g1"})
    time.sleep(0.1)
    assert s.agent.turns == [] and s.view()["on"] is False  # chega desligado
    s.on()
    until(lambda: all(s.wm.get_task(t.id).status == "DONE" for t in (low, high, first)))
    assert [next(name for name in ("Baixa", "Alta", "Média") if name in t.label) for t in s.agent.turns] == ["Alta", "Média", "Baixa"]
    late = s.ready("Chegou depois")
    until(lambda: s.wm.get_task(late.id).status == "DONE")
    assert s.wm.get_task(todo.id).status == "TODO" and s.wm.get_task(goal.id).status == "READY"
    until(lambda: s.view()["cards"] == 4)


def test_dragging_the_same_card_does_not_run_it_twice(setup):
    s = setup
    s.agent.gate.clear()
    card = s.ready("Um")
    s.on()
    until(lambda: s.agent.turns)
    with pytest.raises(CardBusy):
        s.runner.request(s.ws, card.id)
    s.runner.set_auto(s.ws, on=False, max_cards=10, max_usd=2.0)
    waiting = s.ready("Dois")
    s.agent.gate.set()
    assert finished(s, card.id).status == "DONE"  # desligar não corta o que já começou
    until(s.idle)
    time.sleep(0.1)
    assert len(s.agent.turns) == 1 and s.wm.get_task(waiting.id).status == "READY"


def test_daily_card_limit_turns_it_off_and_a_new_day_resets(setup):
    s = setup
    cards = [s.ready(name) for name in ("Um", "Dois", "Três")]
    s.on(cards=2)
    until(lambda: not s.view()["on"])
    assert [s.wm.get_task(c.id).status for c in cards] == ["DONE", "DONE", "READY"]
    assert "2 cards por dia" in s.view()["off_reason"]
    with pytest.raises(CardBusy, match="amanhã"):
        s.on(cards=2)
    s.day = "2026-12-31"
    s.on(cards=2)
    until(lambda: s.wm.get_task(cards[2].id).status == "DONE")
    until(lambda: s.view()["cards"] == 1)


def test_daily_spend_limit_caps_the_card_and_turns_it_off(setup):
    s = setup
    s.cost = 0.2
    cards = [s.ready(name) for name in ("Um", "Dois", "Três")]
    s.on(usd=0.7)  # cada card gasta 0,20 ao executar e 0,20 ao conferir
    until(lambda: not s.view()["on"])
    until(s.idle)
    assert "US$ 0,70" in s.view()["off_reason"] and s.view()["usd"] == pytest.approx(0.7)
    assert s.agent.reviewed[1].max_usd == pytest.approx(0.1)  # só o que sobrou do dia
    assert s.wm.get_task(cards[2].id).status == "READY"


def test_three_failures_in_a_row_turn_it_off(setup):
    s = setup
    broken = CardOutcome("failed", "quebrou")
    s.agent.answers = [broken, DONE, broken, broken, broken, DONE]
    for number in range(6):
        s.ready(f"Card {number}")
    s.on()
    until(lambda: not s.view()["on"])
    until(s.idle)
    assert len(s.agent.turns) == 5 and "3 cards seguidos" in s.view()["off_reason"]


def test_card_waiting_for_the_person_only_holds_its_dependents(setup):
    s = setup
    s.agent.answers = [CardOutcome("approval", "npm install")]
    first = s.ready("Pede aprovação", priority="high")
    child, other = s.ready("Depende", parent_id=first.id), s.ready("Livre")
    s.on()
    until(lambda: s.wm.get_task(other.id).status == "DONE")
    assert s.wm.get_task(first.id).status == "BLOCKED" and s.wm.get_task(child.id).status == "READY"
    assert s.view()["on"]


def test_restart_keeps_it_on_and_does_not_repeat_the_cut_card(setup):
    s = setup
    cut, following = s.ready("Cortado", priority="high"), s.ready("Seguinte")
    s.auto.set(str(s.ws.resolve()), on=True, max_cards=5, max_usd=3.0)
    assert s.auto.start(str(s.ws.resolve()), 1.0) == 1.0
    assert CardBoard(s.ws).claim(cut.id, auto=True).status == "IN_PROGRESS"  # o processo morre aqui
    s.build().recover([s.ws])
    until(lambda: s.wm.get_task(following.id).status == "DONE")
    assert s.wm.get_task(cut.id).status == "BLOCKED" and len(s.agent.turns) == 1
    until(lambda: s.view()["cards"] == 2)
    assert s.view()["on"] and s.view()["usd"] == 1.0  # gasto desconhecido conta inteiro


def test_kill_switch_pauses_without_touching_cards(setup):
    s = setup
    s.paused = True
    card = s.ready("Um")
    s.on()
    time.sleep(0.15)
    assert s.wm.get_task(card.id).status == "READY" and s.view()["on"]
    s.paused = False
    until(lambda: s.wm.get_task(card.id).status == "DONE")


def test_review_sends_the_card_back_once_and_then_blocks(setup):
    s = setup
    s.agent.reviews = [REJECTED]
    fixed = s.wm.add_task("Corrige", description=LONG, status="TODO")
    s.runner.request(s.ws, fixed.id)
    assert finished(s, fixed.id).status == "DONE"
    assert len(s.agent.turns) == 2 and "DESC10" in s.agent.turns[1].prompt
    review = s.agent.reviewed[0]
    assert review.reading and "pytest" in review.prompt and review.session_id != s.agent.turns[0].session_id
    s.agent.reviews = [REJECTED, REJECTED]
    wrong = s.wm.add_task("Não corrige", description=LONG, status="TODO")
    s.runner.request(s.ws, wrong.id)
    blocked = finished(s, wrong.id)
    assert blocked.status == "BLOCKED" and "DESC10" in blocked.metadata["last_error"]
    s.agent.reviews = [CardOutcome("completed", "Não sei.")]
    unknown = s.wm.add_task("Sem conferência", description=LONG, status="TODO")
    s.runner.request(s.ws, unknown.id)
    assert "não consegui conferir" in finished(s, unknown.id).metadata["last_error"]


def test_ready_without_release_waits_until_the_person_turns_it_on(setup):
    s = setup
    s.on()
    promoted = s.wm.add_task("Promovido sozinho", description=LONG, status="READY")
    time.sleep(0.1)
    assert s.agent.turns == []
    CardBoard(s.ws).move(promoted.id, "TODO", seen="READY")
    CardBoard(s.ws).move(promoted.id, "READY", seen="TODO")
    until(lambda: s.wm.get_task(promoted.id).status == "DONE")


def test_unreadable_state_means_off(tmp_path):
    path = tmp_path / "auto.json"
    path.write_text("{quebrado", encoding="utf-8")
    assert AutoMode(lambda: path, lambda: "d").enabled() == []


def test_panel_turns_it_on_with_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cr, "_AUTO_POLL_S", 0.02)
    ws, agent = tmp_path / "ws", Agent()
    wm = get_workspace_manager(ws)
    wm.init_project("P")
    card = wm.add_task("Já estava em Pronta", description=LONG, status="READY")
    runner = CardRunner(Backend(agent.run, lambda _r: None, lambda _s: ""), AutoMode(lambda: tmp_path / "auto.json"))
    app = FastAPI()
    app.include_router(desktop_api.build_desktop_router(get_workspace=lambda: ws, runtime_root=tmp_path / "rt", card_runner=runner))
    client = TestClient(app)
    before = client.get("/api/kanban").json()
    assert before["auto"] == {"on": False, "max_cards": 10, "max_usd": 2.0, "off_reason": "", "cards": 0, "usd": 0.0}
    for bad in ({"on": True}, {"on": "sim", "max_cards": 1, "max_usd": 1}, {"on": True, "max_cards": 0, "max_usd": 1},
                {"on": True, "max_cards": 5, "max_usd": 500}):
        assert client.put("/api/kanban/auto", json=bad).status_code == 400
    assert client.put("/api/kanban/auto", json={"on": True, "max_cards": 5, "max_usd": 1.5}).json()["on"] is True
    assert client.get("/api/kanban").json()["revision"] != before["revision"]
    until(lambda: wm.get_task(card.id).status == "DONE")
    runner.close()
