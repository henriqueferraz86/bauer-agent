"""Contratos públicos do loop compartilhado por CLI e servidor."""

from pathlib import Path

from bauer.agent import _build_system_prompt
from bauer.tool_router import ToolRouter


def _router(tmp_path: Path) -> ToolRouter:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return ToolRouter(workspace=workspace)


def test_prompt_nao_ensina_tool_call_como_texto(tmp_path: Path):
    prompt = _build_system_prompt(_router(tmp_path))

    assert "function calling nativo" in prompt
    assert '"action"' not in prompt
