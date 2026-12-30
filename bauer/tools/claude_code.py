"""Tool claude_code: entrega uma tarefa de leitura ao Claude Code oficial."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from ..claude_code import MODELS, ClaudeCodeError, run_task
from .base import ToolError


class ClaudeCodeToolsMixin:

    if TYPE_CHECKING:
        workspace: Path

    def _claude_code(self, args: dict) -> str:
        task = str(args.get("task", "") or "").strip()
        model = str(args.get("model", "") or "").strip().lower()
        if not task:
            raise ToolError("claude_code requer 'task'.")
        if model and model not in MODELS:
            raise ToolError(f"claude_code: 'model' deve ser um de {', '.join(MODELS)}.")
        try:
            return run_task(task, Path(self.workspace), model)
        except ClaudeCodeError as exc:
            raise ToolError(str(exc)) from exc
