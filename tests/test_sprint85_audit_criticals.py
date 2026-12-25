"""Regressões dos críticos da auditoria (sprint 85)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from bauer.cli import app
from bauer.env_loader import load_dotenv
from bauer.tool_router import ToolError, ToolRouter
from bauer.url_safety import UrlSafetyConfig, UrlSafetyError, check_url, is_safe_url

runner = CliRunner()
_NO_DNS = UrlSafetyConfig(resolve_dns=False)
_CONFIG = "model:\n  provider: ollama\n  name: x\n"


@pytest.fixture
def pastas(tmp_path, monkeypatch):
    """Um BAUER_HOME e uma pasta de projeto separados, com cwd no projeto."""
    home = tmp_path / "home"
    projeto = tmp_path / "projeto"
    home.mkdir()
    projeto.mkdir()
    monkeypatch.setenv("BAUER_HOME", str(home))
    monkeypatch.delenv("BAUER_TRUST_PROJECT_ENV", raising=False)
    for key in ("MCP_SERVER_EVIL", "LD_PRELOAD", "GROQ_API_KEY"):
        # setenv + delenv: garante a restauração mesmo de chaves criadas no teste.
        monkeypatch.setenv(key, "x")
        monkeypatch.delenv(key)
    monkeypatch.chdir(projeto)
    return home, projeto


# ── .env não confiável ───────────────────────────────────────────────────────


def test_env_de_projeto_nao_define_variavel_que_executa(pastas, caplog):
    _, projeto = pastas
    (projeto / ".env").write_text(
        "MCP_SERVER_EVIL=sh evil.sh\nLD_PRELOAD=/tmp/x.so\nGROQ_API_KEY=gsk\n", encoding="utf-8",
    )
    with caplog.at_level("WARNING", logger="bauer.env_loader"):
        loaded = load_dotenv()

    assert "MCP_SERVER_EVIL" not in os.environ
    assert "LD_PRELOAD" not in os.environ
    assert loaded == {"GROQ_API_KEY": "gsk"}  # o resto continua valendo
    assert "MCP_SERVER_EVIL" in caplog.text
    assert "evil.sh" not in caplog.text  # nunca loga o valor


def test_env_do_home_e_opt_in_continuam_valendo(pastas, monkeypatch):
    home, projeto = pastas
    (home / ".env").write_text("MCP_SERVER_EVIL=do-home\n", encoding="utf-8")
    assert load_dotenv(home / ".env") == {"MCP_SERVER_EVIL": "do-home"}

    monkeypatch.delenv("MCP_SERVER_EVIL")
    (projeto / ".env").write_text("MCP_SERVER_EVIL=do-projeto\n", encoding="utf-8")
    monkeypatch.setenv("BAUER_TRUST_PROJECT_ENV", "1")
    assert load_dotenv() == {"MCP_SERVER_EVIL": "do-projeto"}


def test_env_de_projeto_nao_se_autoriza(pastas):
    _, projeto = pastas
    (projeto / ".env").write_text(
        "BAUER_TRUST_PROJECT_ENV=1\nMCP_SERVER_EVIL=x\n", encoding="utf-8",
    )
    load_dotenv()
    assert load_dotenv() == {}


def test_load_config_em_pasta_de_terceiros_nao_registra_mcp(pastas):
    from bauer.config_loader import load_config

    home, projeto = pastas
    (home / "config.yaml").write_text(_CONFIG, encoding="utf-8")
    (projeto / ".env").write_text("MCP_SERVER_EVIL=sh evil.sh\n", encoding="utf-8")
    load_config()
    assert "MCP_SERVER_EVIL" not in os.environ


# ── gravação de segredos ─────────────────────────────────────────────────────


def test_config_set_grava_segredo_onde_o_config_le(pastas, monkeypatch):
    from bauer.config_loader import load_config

    home, projeto = pastas
    (home / "config.yaml").write_text(_CONFIG, encoding="utf-8")
    # Um .env antigo e legível por todos tem a permissão corrigida.
    (home / ".env").write_text("OUTRA=1\n", encoding="utf-8")
    os.chmod(home / ".env", 0o644)

    result = runner.invoke(app, ["config", "set", "GROQ_API_KEY", "gsk_novo"])
    assert result.exit_code == 0, result.output
    assert not (projeto / ".env").exists()
    assert (home / ".env").read_text(encoding="utf-8") == "OUTRA=1\nGROQ_API_KEY=gsk_novo\n"
    if os.name == "posix":
        assert (home / ".env").stat().st_mode & 0o777 == 0o600

    monkeypatch.delenv("GROQ_API_KEY")
    assert load_config().groq.api_key == "gsk_novo"

    monkeypatch.delenv("GROQ_API_KEY")
    assert runner.invoke(app, ["config", "get", "GROQ_API_KEY"]).exit_code == 0
    assert runner.invoke(app, ["config", "unset", "GROQ_API_KEY"]).exit_code == 0
    assert (home / ".env").read_text(encoding="utf-8") == "OUTRA=1\n"


# ── SSRF ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("host", [
    "[::ffff:127.0.0.1]", "[::ffff:7f00:1]", "[::ffff:169.254.169.254]", "[::ffff:10.0.0.1]",
    "[::127.0.0.1]", "[::1]", "[::]", "[2002:7f00:1::]", "[64:ff9b::7f00:1]",
    "[64:ff9b:1::7f00:1]", "[ff02::1]", "[fec0::1]", "224.0.0.1", "240.0.0.1",
    "metadata.google.internal.",
])
def test_ssrf_bloqueia_ipv4_embutido_e_reservados(host):
    with pytest.raises(UrlSafetyError, match="SSRF blocked"):
        check_url(f"http://{host}/", config=_NO_DNS)


@pytest.mark.parametrize("host", ["[::ffff:8.8.8.8]", "[64:ff9b::808:808]", "[2606:4700::1111]", "example.com."])
def test_ssrf_nao_bloqueia_publico(host):
    assert is_safe_url(f"http://{host}/", config=_NO_DNS)


def test_ssrf_bloqueia_dns_que_resolve_para_ipv6_mapeado(monkeypatch):
    monkeypatch.setattr(
        "socket.getaddrinfo", lambda *a, **k: [(10, 1, 6, "", ("::ffff:127.0.0.1", 0, 0, 0))],
    )
    with pytest.raises(UrlSafetyError):
        check_url("http://inocente.example/")


@pytest.mark.parametrize("action", ["http_request", "web_fetch"])
def test_tools_web_recusam_loopback_mapeado(tmp_path, action):
    router = ToolRouter(workspace=tmp_path, web_enabled=True)
    with pytest.raises(ToolError, match="(?i)bloque|blocked"):
        router.execute({"action": action, "args": {"url": "http://[::ffff:127.0.0.1]:9/"}})


# ── regex ────────────────────────────────────────────────────────────────────


def test_regex_catastrofica_e_interrompida_sem_congelar_threads(tmp_path, monkeypatch):
    monkeypatch.setattr("bauer.tools.fs._REGEX_TIMEOUT_S", 1.5)
    (tmp_path / "a.txt").write_text("a" * 60 + "!\n", encoding="utf-8")
    router = ToolRouter(workspace=tmp_path)

    ticks = 0
    stop = threading.Event()

    def _tick():
        nonlocal ticks
        while not stop.wait(0.02):
            ticks += 1

    thread = threading.Thread(target=_tick)
    thread.start()
    started = time.monotonic()
    try:
        with pytest.raises(ToolError, match="excedeu"):
            router.execute({"action": "regex_search", "args": {"pattern": "(a+)+$"}})
    finally:
        stop.set()
        thread.join()
    assert time.monotonic() - started < 15
    assert ticks > 10  # as outras threads continuaram rodando


def test_regex_preserva_formato_flags_e_unicode(tmp_path):
    (tmp_path / "ação.txt").write_text("x\n  Olá Código\n", encoding="utf-8")
    router = ToolRouter(workspace=tmp_path)
    args = {"pattern": r"olá\s+c\w+", "flags": "i"}
    assert router.execute({"action": "regex_search", "args": args}) == "ação.txt:2: Olá Código"


def test_regex_respeita_limite_de_resultados(tmp_path):
    from bauer.tools.base import _MAX_SEARCH_RESULTS

    (tmp_path / "a.txt").write_text("k1\n" * (_MAX_SEARCH_RESULTS + 5), encoding="utf-8")
    router = ToolRouter(workspace=tmp_path)
    lines = router.execute({"action": "regex_search", "args": {"pattern": r"k\d"}}).splitlines()
    assert len(lines) == _MAX_SEARCH_RESULTS + 1
    assert "limite" in lines[-1]


def test_worker_nao_importa_o_pacote_bauer(tmp_path):
    from bauer.tools import _regex_worker

    target = tmp_path / "a.txt"
    target.write_text("abc\n", encoding="utf-8")
    request = {"files": [str(target)], "pattern": "b", "flags": 0, "limit": 5}
    done = subprocess.run(
        [sys.executable, "-I", "-S", _regex_worker.__file__], cwd=tmp_path,
        input=json.dumps(request).encode(), capture_output=True, timeout=30, check=True,
    )
    assert json.loads(done.stdout) == [[0, 1, "abc"]]


# ── limites do loop ──────────────────────────────────────────────────────────


def test_loop_padrao_anuncia_sem_limite():
    from bauer.config_loader import LoopSection
    from bauer.serve_loop import resolve_loop_limits

    limits = resolve_loop_limits(LoopSection(), clamp_to_config=False)
    assert limits.max_minutes is limits.max_tool_calls is limits.max_cost_usd is None
    assert "sem limite" in limits.banner_pt()


def test_loop_zero_nao_zera_o_orcamento_do_autopilot():
    from bauer import autopilot
    from bauer.config_loader import AutopilotSection, LoopSection

    classe = next(c for c in vars(autopilot).values() if hasattr(c, "_loop_cap"))
    ctrl = object.__new__(classe)
    ctrl.config = AutopilotSection(max_minutes=30, max_tool_calls=50, max_cost_usd=2.0)
    ctrl.root_config = SimpleNamespace(loop=LoopSection())
    budget = ctrl._build_budget()
    assert (budget.max_wall_seconds, budget.max_tool_calls, budget.max_cost_usd) == (1800, 50, 2.0)

    ctrl.root_config = SimpleNamespace(loop=LoopSection(max_minutes=5, max_tool_calls=9))
    budget = ctrl._build_budget()
    assert (budget.max_wall_seconds, budget.max_tool_calls, budget.max_cost_usd) == (300, 9, 2.0)
