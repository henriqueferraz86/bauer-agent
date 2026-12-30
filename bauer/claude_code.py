"""Ponte com o Claude Code oficial: login pelo navegador e tarefas só leitura.

O Bauer não implementa login da Anthropic nem lê a credencial. Ele inicia o
binário oficial, sem modificá-lo, mostra ao dono o link que o binário emite e
repassa o código de volta à entrada desse mesmo processo. Quem autentica,
guarda e renova o acesso é o Claude Code, numa pasta de configuração própria.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .paths import get_bauer_home
from .process_control import run_process, terminate_process_tree

logger = logging.getLogger("bauer.claude_code")

MODELS = ("haiku", "sonnet", "opus")
TASK_TIMEOUT_SECONDS = 570
MAX_RESULT_CHARS = 20_000

_LOGIN_HOSTS = frozenset({"claude.ai", "claude.com", "platform.claude.com"})
_URL = re.compile(r"https://[^\s\x1b\x07]+")
_CODE = re.compile(r"[A-Za-z0-9._~#=+/-]{8,4096}")
# Só o necessário para rodar: as chaves do Bauer não chegam ao processo, e uma
# ANTHROPIC_API_KEY do .env não troca a assinatura por cobrança de API.
_ENV_ALLOWED = (
    "PATH", "HOME", "USER", "LANG", "LC_ALL", "TZ", "TMPDIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS",
    "SYSTEMROOT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "COMSPEC",
)


class ClaudeCodeError(RuntimeError):
    """Falha segura e apresentável."""


def find_binary() -> str | None:
    return shutil.which("claude")


def config_dir() -> Path:
    return get_bauer_home() / "claude-code"


def is_ready() -> bool:
    """Instalado e com login feito pelo painel. Não abre a credencial."""
    return find_binary() is not None and (config_dir() / ".credentials.json").is_file()


def _environment() -> dict[str, str]:
    env = {key: os.environ[key] for key in _ENV_ALLOWED if key in os.environ}
    env["CLAUDE_CONFIG_DIR"] = str(config_dir())
    env["DISABLE_AUTOUPDATER"] = "1"
    return env


def _require_binary() -> str:
    binary = find_binary()
    if binary is None:
        raise ClaudeCodeError("O Claude Code não está instalado neste servidor.")
    return binary


def _prepare_config_dir() -> None:
    path = config_dir()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        path.chmod(0o700)


def _is_login_url(raw: str) -> bool:
    url = urlparse(raw)
    return url.scheme == "https" and url.hostname in _LOGIN_HOSTS and "/oauth/" in url.path


class ClaudeCodeLogin:
    """Um login por vez: inicia o processo oficial e repassa o código."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 600,
        url_timeout: float = 20,
        finish_timeout: float = 45,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.url_timeout = url_timeout
        self.finish_timeout = finish_timeout
        self._clock = clock
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._url = ""
        self._expires_at = 0.0
        self._error = ""

    def start(self) -> dict[str, Any]:
        with self._lock:
            self._expire()
            if self._proc is not None and self._proc.poll() is None:
                return {"authorization_url": self._url, "expires_at": int(self._expires_at)}
            self._stop()
            binary = _require_binary()
            _prepare_config_dir()
            self._error = ""
            proc = subprocess.Popen(
                [binary, "auth", "login", "--claudeai"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                env=_environment(), start_new_session=os.name != "nt",
            )
            found = threading.Event()
            urls: list[str] = []

            def read_output() -> None:
                # Lê até o fim para o processo não travar com a saída cheia. O
                # texto não vai para o log: contém o link da transação.
                for line in proc.stdout or ():
                    if not urls:
                        match = _URL.search(line)
                        if match and _is_login_url(match.group(0)):
                            urls.append(match.group(0))
                            found.set()
                found.set()

            threading.Thread(target=read_output, name="bauer-claude-login", daemon=True).start()
            found.wait(self.url_timeout)
            self._proc = proc
            if not urls:
                self._stop()
                raise ClaudeCodeError("O Claude Code não devolveu o link de login. Tente de novo.")
            self._url = urls[0]
            self._expires_at = self._clock() + self.ttl_seconds
            return {"authorization_url": self._url, "expires_at": int(self._expires_at)}

    def submit_code(self, code: str) -> dict[str, Any]:
        code = code.strip()
        if not _CODE.fullmatch(code):
            raise ClaudeCodeError("Código inválido. Copie o código inteiro mostrado pela Anthropic.")
        with self._lock:
            self._expire()
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None:
                self._stop()
                raise ClaudeCodeError("Este login expirou. Clique em Conectar para começar outro.")
            try:
                proc.stdin.write(code + "\n")
                proc.stdin.flush()
                accepted = proc.wait(timeout=self.finish_timeout) == 0
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.warning("claude code login did not finish (%s)", type(exc).__name__)
                accepted = False
            self._stop()
            self._error = "" if accepted else (
                "A Anthropic não aceitou o código. Clique em Conectar para gerar outro."
            )
        return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._expire()
            pending = self._proc is not None and self._proc.poll() is None
            error = self._error
        account = _auth_status() if is_ready() else {}
        connected = account.get("loggedIn") is True
        return {
            "installed": find_binary() is not None,
            "connected": connected,
            "status": "connected" if connected else "pending" if pending else
                      "error" if error else "disconnected",
            "plan": str(account.get("subscriptionType") or "") if connected else "",
            "login_expires_at": account.get("loginExpiresAt") if connected else None,
            "error": "" if connected else error,
        }

    def cancel(self) -> None:
        with self._lock:
            self._stop()
            self._error = ""

    def logout(self) -> bool:
        self.cancel()
        if not is_ready():
            return False
        try:
            done = subprocess.run(
                [_require_binary(), "auth", "logout"], env=_environment(),
                stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ClaudeCodeError("Não foi possível desconectar o Claude Code.") from exc
        if done.returncode != 0:
            raise ClaudeCodeError("Não foi possível desconectar o Claude Code.")
        return True

    def _expire(self) -> None:
        if self._proc is not None and self._clock() > self._expires_at:
            self._stop()
            self._error = "O login expirou. Clique em Conectar para começar outro."

    def _stop(self) -> None:
        proc, self._proc, self._url = self._proc, None, ""
        if proc is None:
            return
        if proc.poll() is None:
            terminate_process_tree(proc)
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                logger.debug("claude code login input already closed")


def _auth_status() -> dict[str, Any]:
    try:
        done = subprocess.run(
            [_require_binary(), "auth", "status", "--json"], env=_environment(),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=15, check=False,
        )
        data = json.loads(done.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        logger.warning("claude code status failed (%s)", type(exc).__name__)
        return {}
    return data if isinstance(data, dict) else {}


def task_command(binary: str, model: str = "") -> list[str]:
    """Só leitura, preso à pasta atual, sem extensões nem arquivos `.env`."""
    command = [
        binary, "-p", "--restricted",
        "--tools", "Read,Glob,Grep",
        "--disallowedTools", "Read(**/.env)", "Read(**/.env.*)",
        "--strict-mcp-config", "--disable-slash-commands",
        "--permission-mode", "dontAsk", "--permission-prompts", "none",
        "--no-session-persistence", "--output-format", "json",
    ]
    return [*command, "--model", model] if model else command


def run_task(task: str, folder: Path, model: str = "") -> str:
    """Entrega a tarefa ao Claude Code. O botão de parar encerra o processo."""
    if not is_ready():
        raise ClaudeCodeError("Claude Code não conectado. Conecte em Configurações.")
    try:
        done = run_process(
            task_command(_require_binary(), model), input=task, cwd=str(folder),
            env=_environment(), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=TASK_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise ClaudeCodeError("O Claude Code passou do tempo limite e foi encerrado.") from exc
    except OSError as exc:
        raise ClaudeCodeError("Não foi possível iniciar o Claude Code.") from exc
    try:
        data = json.loads(done.stdout)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ClaudeCodeError(f"O Claude Code terminou sem resposta (código {done.returncode}).")
    result = str(data.get("result") or "").strip()
    if data.get("is_error") or not result:
        raise ClaudeCodeError(f"O Claude Code falhou: {result[:500] or 'sem resposta'}")
    if len(result) > MAX_RESULT_CHARS:
        result = result[:MAX_RESULT_CHARS] + "\n[resposta cortada]"
    return result
