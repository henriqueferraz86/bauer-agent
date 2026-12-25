"""Qual motor a CLI usa, conforme ``runtime.cli_default_adapter``.

O turno pelo Agno está em ``test_agent_agno_turn.py``.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import bauer.config_loader as config_loader
from bauer.tool_router import ToolRouter


# ─── _resolve_cli_runtime_adapter: leitura best-effort do config ───────────


def test_resolve_reads_agno_from_config(monkeypatch):
    from bauer.agent import _resolve_cli_runtime_adapter

    monkeypatch.setattr(
        config_loader, "load_config",
        lambda: SimpleNamespace(runtime=SimpleNamespace(cli_default_adapter="agno")),
    )
    assert _resolve_cli_runtime_adapter() == "agno"


def test_resolve_reads_bauer_native_from_config(monkeypatch):
    from bauer.agent import _resolve_cli_runtime_adapter

    monkeypatch.setattr(
        config_loader, "load_config",
        lambda: SimpleNamespace(runtime=SimpleNamespace(cli_default_adapter="bauer_native")),
    )
    assert _resolve_cli_runtime_adapter() == "bauer_native"


def test_resolve_normalizes_case_and_whitespace(monkeypatch):
    from bauer.agent import _resolve_cli_runtime_adapter

    monkeypatch.setattr(
        config_loader, "load_config",
        lambda: SimpleNamespace(runtime=SimpleNamespace(cli_default_adapter=" AGNO \n")),
    )
    assert _resolve_cli_runtime_adapter() == "agno"


def test_resolve_returns_empty_when_runtime_section_missing(monkeypatch):
    """Config double sem seção `runtime` (ex.: mocks legados de outros testes)."""
    from bauer.agent import _resolve_cli_runtime_adapter

    monkeypatch.setattr(config_loader, "load_config", lambda: SimpleNamespace())
    assert _resolve_cli_runtime_adapter() == ""


def test_resolve_returns_empty_on_config_error(monkeypatch, tmp_path: Path):
    """cwd sem config.yaml (e BAUER_HOME vazio, via conftest) -> ConfigError -> ""."""
    from bauer.agent import _resolve_cli_runtime_adapter

    monkeypatch.chdir(tmp_path)
    assert _resolve_cli_runtime_adapter() == ""


def test_resolve_returns_empty_on_unexpected_exception(monkeypatch):
    """Qualquer falha de leitura é best-effort — nunca propaga, nunca quebra o turno."""
    from bauer.agent import _resolve_cli_runtime_adapter

    def _boom():
        raise RuntimeError("disco falhou")

    monkeypatch.setattr(config_loader, "load_config", _boom)
    assert _resolve_cli_runtime_adapter() == ""


# ─── run_agent_session: branch de executor dado o adapter resolvido ────────


def _capture_client(seen: dict) -> MagicMock:
    client = MagicMock()

    def _cap(model, messages, *a, **k):
        seen.setdefault("models", []).append(model)
        return iter(["ok"])

    client.chat_stream.side_effect = _cap
    client._provider = "openrouter"
    return client


class _FakeKernel:
    """Grava e chama o `executor` recebido por `.execute()`."""

    def __init__(self):
        self.executors: list = []

    def execute(self, request, *, executor=None):
        self.executors.append(executor)
        result = executor({}) or {}
        status = result.get("status", "completed")
        return SimpleNamespace(
            ok=(status == "completed"), status=status,
            output=result.get("output", ""), error=result.get("error"),
            policy_reason=None, approval_id=None,
        )


def _run_session_with_fake_kernel(tmp_path: Path, resolved_adapter: str):
    from bauer.agent import run_agent_session
    from rich.console import Console

    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    seen: dict = {}
    client = _capture_client(seen)
    kernel = _FakeKernel()
    console = Console(record=True, width=120)

    with patch("builtins.input", side_effect=["diga oi", EOFError]), \
         patch("bauer.agent._try_parse_tool", return_value=None), \
         patch("bauer.agent._resolve_cli_runtime_adapter", return_value=resolved_adapter):
        run_agent_session(
            client, "primary-model", 4096, console,
            ToolRouter(workspace=ws), kernel=kernel,
        )
    return kernel, seen, console.export_text()


def test_bauer_native_adapter_calls_execute_with_closure(tmp_path: Path):
    kernel, seen, _ = _run_session_with_fake_kernel(tmp_path, "bauer_native")
    assert len(kernel.executors) == 1
    assert kernel.executors[0] is not None
    assert callable(kernel.executors[0])
    assert seen["models"] == ["primary-model"]  # motor nativo real rodou


def test_missing_adapter_config_falls_back_to_bauer_native(tmp_path: Path):
    """ausente/erro de leitura ("") -> continua usando o executor nativo."""
    kernel, seen, _ = _run_session_with_fake_kernel(tmp_path, "")
    assert len(kernel.executors) == 1
    assert kernel.executors[0] is not None
    assert seen["models"] == ["primary-model"]
