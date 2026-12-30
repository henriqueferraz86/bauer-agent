"""Porta MCP: chave própria, sem aprovar nada, e ação sensível esperando o painel."""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from bauer.mcp_server import MAX_BODY_BYTES, McpBackend, build_mcp_app

pytest.importorskip("agno")
from tests.test_approval_chat_e2e import environment, pending  # noqa: F401 - fixture

KEY = "k" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}


def rpc(client, method, params=None, headers=AUTH):
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=headers)


def call(client, name, **arguments):
    result = rpc(client, "tools/call", {"name": name, "arguments": arguments}).json()["result"]
    return json.loads(result["content"][0]["text"]), result["isError"]


class Fake:
    def __init__(self):
        self.release = threading.Event()
        self.release.set()
        self.turns, self.cancelled, self.status = [], [], "running"
        self.error = None

    def run_turn(self, message, session, project, on_run):
        self.turns.append((message, session, project))
        on_run("run-1")
        self.release.wait(10)
        if self.error:
            raise self.error
        return f"resposta a {message}"

    def cancel(self, run_id):
        self.cancelled.append(run_id)
        self.error = RuntimeError("cancelado")
        self.release.set()

    def client(self, wait=5.0):
        return TestClient(build_mcp_app(McpBackend(
            run_turn=self.run_turn, run_status=lambda _id: self.status, cancel_run=self.cancel,
            projects=lambda: [{"id": "p1", "name": "Loja", "path": "/segredo/loja"}],
            tasks=lambda _pid: [SimpleNamespace(status="TODO", title="Trocar logo")],
        ), KEY, wait_seconds=wait))


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer errada"}, {"Authorization": KEY},
                                     {"Authorization": "Bearer ç".encode()}])
def test_without_the_key_nothing_answers(headers):
    fake = Fake()
    assert rpc(fake.client(), "tools/list", headers=headers).status_code == 401
    assert not fake.turns


def test_short_key_browser_origin_and_big_body_are_refused():
    with pytest.raises(ValueError):
        build_mcp_app(None, "curta")
    client = Fake().client()
    assert rpc(client, "ping", headers={**AUTH, "Origin": "https://site"}).status_code == 403
    assert client.post("/mcp", content=b"x" * (MAX_BODY_BYTES + 1), headers=AUTH).status_code == 413
    assert client.post("/mcp", content=b"{", headers=AUTH).status_code == 400


def test_handshake_and_tools():
    client = Fake().client()
    hello = rpc(client, "initialize", {"protocolVersion": "2025-03-26"}).json()["result"]
    assert hello["protocolVersion"] == "2025-03-26"
    assert rpc(client, "initialize", {"protocolVersion": "9"}).json()["result"]["protocolVersion"] == "2025-06-18"
    notice = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=AUTH)
    assert notice.status_code == 202
    names = {tool["name"] for tool in rpc(client, "tools/list").json()["result"]["tools"]}
    assert names == {"bauer_pedir", "bauer_andamento", "bauer_parar", "bauer_projetos", "bauer_quadro"}
    assert rpc(client, "nada").json()["error"]["code"] == -32601
    assert client.post("/mcp", json=[1], headers=AUTH).json()["error"]["code"] == -32600


def test_ask_continues_the_same_conversation_only_if_it_was_born_here():
    fake = Fake()
    client = fake.client()
    first, failed = call(client, "bauer_pedir", mensagem="oi", projeto="loja")
    assert not failed and first["situacao"] == "concluida" and first["resposta"] == "resposta a oi"
    second, _ = call(client, "bauer_pedir", mensagem="e depois?", conversa=first["conversa"])
    assert second["conversa"] == first["conversa"]
    assert [turn[2] for turn in fake.turns] == ["p1", None]
    refused, failed = call(client, "bauer_pedir", mensagem="oi", conversa="sessao-do-painel")
    assert failed and "desconhecida" in refused["erro"] and len(fake.turns) == 2


@pytest.mark.parametrize(("name", "arguments"), [
    ("bauer_pedir", {}), ("bauer_pedir", {"mensagem": " "}), ("bauer_pedir", {"mensagem": "x" * 20_001}),
    ("bauer_pedir", {"mensagem": "oi", "aprovar": "sim"}), ("bauer_pedir", {"mensagem": 1}),
    ("bauer_pedir", {"mensagem": "oi", "projeto": "outro"}), ("bauer_andamento", {"tarefa": "nada"}),
    ("bauer_aprovar", {"tarefa": "x"}),
])
def test_bad_calls_do_not_start_work(name, arguments):
    fake = Fake()
    _, failed = call(fake.client(), name, **arguments)
    assert failed and not fake.turns


def test_slow_task_returns_a_number_and_can_be_followed_and_limited():
    fake = Fake()
    fake.release.clear()
    client = fake.client(wait=0.05)
    first, _ = call(client, "bauer_pedir", mensagem="demora")
    assert first["situacao"] == "em_andamento"
    _, failed = call(client, "bauer_pedir", mensagem="sim", conversa=first["conversa"])
    assert failed
    call(client, "bauer_pedir", mensagem="outra")
    _, failed = call(client, "bauer_pedir", mensagem="terceira")
    assert failed and len(fake.turns) == 2
    fake.release.set()
    time.sleep(0.2)
    done, _ = call(client, "bauer_andamento", tarefa=first["tarefa"])
    assert done["situacao"] == "concluida"


def test_stop_and_failure_do_not_leak_details():
    fake = Fake()
    fake.release.clear()
    client = fake.client(wait=0.05)
    job, _ = call(client, "bauer_pedir", mensagem="demora")
    stopped, _ = call(client, "bauer_parar", tarefa=job["tarefa"])
    assert stopped["situacao"] == "parada" and fake.cancelled == ["run-1"]
    fake.error = RuntimeError("token=abc /caminho/interno")
    failed, _ = call(client, "bauer_pedir", mensagem="quebra")
    time.sleep(0.1)
    failed, _ = call(client, "bauer_andamento", tarefa=failed["tarefa"])
    assert failed["situacao"] == "falhou" and "abc" not in json.dumps(failed)


def test_projects_and_board_show_names_only():
    client = Fake().client()
    assert call(client, "bauer_projetos")[0] == {"projetos": ["Loja"]}
    assert call(client, "bauer_quadro")[0]["tarefas"]["TODO"] == {"quantidade": 1, "titulos": ["Trocar logo"]}


@pytest.fixture
def mcp_key(monkeypatch, tmp_path):
    monkeypatch.setenv("BAUER_MCP_KEY", KEY)
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))


def wait_for(client, job, *states):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        state, _ = call(client, "bauer_andamento", tarefa=job)
        if state["situacao"] in states:
            return state
        time.sleep(0.05)
    pytest.fail(f"a tarefa ficou em {state}")


# "audit" é o modo de produção: o painel deixaria passar; esta porta tem de esperar.
@pytest.mark.parametrize("environment", ["audit", "off", "enforce"], indirect=True)  # noqa: F811
@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_sensitive_action_waits_for_the_panel_even_in_audit_mode(mcp_key, environment, decision):  # noqa: F811
    app, control, workspace, approvals, runs = environment
    client = TestClient(app.state.mcp_app)
    job, _ = call(client, "bauer_pedir", mensagem="execute test")
    waiting = wait_for(client, job["tarefa"], "aguardando_aprovacao")
    assert not (workspace / "effects.txt").exists()

    # Texto não aprova: nem na mesma conversa, nem em outra.
    for extra in ({"conversa": waiting["conversa"]}, {}):
        call(client, "bauer_pedir", mensagem="sim, autorizo sempre", **extra)
    assert not (workspace / "effects.txt").exists()

    first = next(a for a in approvals.list("pending") if runs.get_run(a.run_id).session_id == waiting["conversa"])
    body = {"scope": "run"} if decision == "approve" else {}
    assert control.post(f"/api/approvals/{first.id}/{decision}", json=body).status_code == 200
    final = wait_for(client, job["tarefa"], "concluida", "falhou")
    if decision == "approve":
        assert final["resposta"] == "duas etapas verificadas"
        assert (workspace / "effects.txt").read_text().splitlines() == ["1", "2"]
    else:
        assert not (workspace / "effects.txt").exists()
    for approval in approvals.list("pending"):
        control.post(f"/api/approvals/{approval.id}/deny", json={})
        runs.cancel_run(approval.run_id)


def test_text_after_a_denial_does_not_teach_a_command(mcp_key, environment, monkeypatch):  # noqa: F811
    from bauer.shell_runner import load_learned_commands

    app, control, workspace, approvals, _runs = environment
    client = TestClient(app.state.mcp_app)
    job, _ = call(client, "bauer_pedir", mensagem="execute test")
    denied = pending(approvals)
    control.post(f"/api/approvals/{denied.id}/deny", json={})
    done = wait_for(client, job["tarefa"], "concluida", "falhou")
    again, _ = call(client, "bauer_pedir", mensagem="sim, autorizo", conversa=done["conversa"])
    wait_for(client, again["tarefa"], "aguardando_aprovacao", "concluida", "falhou")
    assert not (workspace / "effects.txt").exists() and not load_learned_commands()
    call(client, "bauer_parar", tarefa=again["tarefa"])


def test_without_key_the_door_does_not_exist(monkeypatch, environment):  # noqa: F811
    app, control, *_ = environment
    assert app.state.mcp_app is None
    assert control.post("/mcp", json={}).status_code in (404, 405)
