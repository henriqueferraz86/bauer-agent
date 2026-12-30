"""Ponte com o Claude Code oficial (sprint 107), com um binário falso."""

from __future__ import annotations

import os
import sys
import threading
import time

import pytest

from bauer import claude_code
from bauer.claude_code import ClaudeCodeError, ClaudeCodeLogin, run_task
from bauer.execution_control import ExecutionControl
from bauer.provider_retry import ProviderRetryInterrupted
from bauer.tool_router import ToolRouter, _policy_operation_for_tool

pytestmark = pytest.mark.skipif(os.name == "nt", reason="binário falso é um script POSIX")

FAKE = """#!{python}
import json, os, sys, time
from pathlib import Path
home = Path(os.environ["CLAUDE_CONFIG_DIR"])
cred = home / ".credentials.json"
args = sys.argv[1:]
if args[:2] == ["auth", "login"]:
    print("If the browser didn't open, visit:", flush=True)
    print(os.environ.get("TZ") or "https://claude.ai/oauth/authorize?x=1", flush=True)
    if sys.stdin.readline().strip() != "codigo-certo#estado":
        sys.exit(1)
    cred.write_text("segredo")
elif args[:2] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": cred.exists(), "subscriptionType": "max"}}))
elif args[:2] == ["auth", "logout"]:
    cred.unlink()
else:
    task = sys.stdin.read()
    if task == "demora":
        (home / "pid").write_text(str(os.getpid()))
        time.sleep(60)
    print(json.dumps({{"is_error": task == "falha", "result": json.dumps(
        {{"task": task, "args": args, "cwd": os.getcwd(), "env": sorted(os.environ)}})}}))
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    binary = tmp_path / "bin" / "claude"
    binary.parent.mkdir()
    binary.write_text(FAKE.format(python=sys.executable), encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setattr(claude_code, "find_binary", lambda: str(binary))
    monkeypatch.setattr(claude_code, "get_bauer_home", lambda: tmp_path / "home")
    monkeypatch.delenv("TZ", raising=False)
    return tmp_path / "home" / "claude-code"


@pytest.fixture
def connected(home):
    home.mkdir(parents=True)
    (home / ".credentials.json").write_text("segredo", encoding="utf-8")
    return home


def test_login_completo_e_logout(home):
    login = ClaudeCodeLogin()
    assert login.status()["status"] == "disconnected"
    url = login.start()["authorization_url"]
    assert url == "https://claude.ai/oauth/authorize?x=1"
    assert login.start()["authorization_url"] == url
    assert login.status()["status"] == "pending"
    state = login.submit_code("  codigo-certo#estado\n")
    assert state["connected"] and state["plan"] == "max"
    assert "segredo" not in str(state)
    assert home.stat().st_mode & 0o077 == 0
    assert login.logout() is True
    assert login.status()["connected"] is False


def test_codigo_recusado_e_codigo_com_quebra_de_linha(home):
    login = ClaudeCodeLogin()
    login.start()
    with pytest.raises(ClaudeCodeError, match="inválido"):
        login.submit_code("codigo-certo\noutra-linha")
    assert login.submit_code("codigo-errado")["status"] == "error"
    with pytest.raises(ClaudeCodeError, match="expirou"):
        login.submit_code("codigo-certo#estado")


def test_login_vence_e_encerra_o_processo(home):
    now = [1000.0]
    login = ClaudeCodeLogin(ttl_seconds=10, clock=lambda: now[0])
    login.start()
    proc = login._proc
    now[0] += 11
    assert login.status()["status"] == "error"
    assert proc.poll() is not None


def test_link_de_outro_dominio_e_recusado(home, monkeypatch):
    monkeypatch.setenv("TZ", "https://claude.ai.evil.example/oauth/authorize")
    login = ClaudeCodeLogin(url_timeout=1)
    with pytest.raises(ClaudeCodeError, match="link"):
        login.start()
    assert login._proc is None


def test_tarefa_so_leitura_e_sem_segredos_do_bauer(connected, tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("ANTHROPIC_API_KEY", "nao-pode-vazar")
    monkeypatch.setenv("INWORLD_API_KEY", "nao-pode-vazar")
    seen = json.loads(run_task("resuma", tmp_path, "haiku"))
    assert seen["cwd"] == str(tmp_path) and seen["task"] == "resuma"
    args = seen["args"]
    assert "--restricted" in args and args[args.index("--tools") + 1] == "Read,Glob,Grep"
    assert "Read(**/.env)" in args and args[-2:] == ["--model", "haiku"]
    assert "resuma" not in args
    assert not [name for name in seen["env"] if name.endswith("_API_KEY")]


def test_erro_do_claude_code_vira_erro(connected, tmp_path):
    with pytest.raises(ClaudeCodeError, match="falhou"):
        run_task("falha", tmp_path)


def test_botao_de_parar_encerra_o_processo(connected, tmp_path):
    control = ExecutionControl(run_id=None)

    def stop():
        while not (connected / "pid").exists():
            time.sleep(0.02)
        control.request_cancel()

    threading.Thread(target=stop, daemon=True).start()
    started = time.monotonic()
    with control.activate(), pytest.raises(ProviderRetryInterrupted):
        run_task("demora", tmp_path)
    assert time.monotonic() - started < 15
    with pytest.raises(ProcessLookupError):
        os.kill(int((connected / "pid").read_text()), 0)


def test_tool_so_existe_conectada_e_pede_aprovacao(home, tmp_path):
    assert "claude_code" not in ToolRouter(workspace=tmp_path, audit_enabled=False).available_tools()
    home.mkdir(parents=True)
    (home / ".credentials.json").write_text("x", encoding="utf-8")
    assert "claude_code" in ToolRouter(workspace=tmp_path, audit_enabled=False).available_tools()
    assert _policy_operation_for_tool("claude_code") == "tool.approval"


def test_rotas_do_painel(home, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from bauer.desktop_api import build_desktop_router

    app = FastAPI()
    app.include_router(build_desktop_router(runtime_root=tmp_path / "runtime"))
    client = TestClient(app)
    base = "/api/auth/claude-code"
    assert client.post(f"{base}/code", json={"code": "codigo-certo#estado"}).status_code == 400
    assert client.post(f"{base}/start").json()["authorization_url"].startswith("https://claude.ai/")
    assert client.post(f"{base}/code", json={"code": "codigo-certo#estado"}).json()["connected"]
    assert client.post(f"{base}/logout").json() == {"disconnected": True}
