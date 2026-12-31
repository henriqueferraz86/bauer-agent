"""Regras de editar e excluir um card, comuns aos dois tipos de armazenamento."""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

from .workspace_errors import WorkspaceError

PRIORITIES = ("critical", "high", "medium", "low")


class CardConflict(WorkspaceError):
    """O card mudou depois que quem edita o abriu."""


class CardBusy(WorkspaceError):
    """O card não pode ser mexido agora."""


def revision(task: Any) -> str:
    """Muda quando muda o que a pessoa edita; comentário novo não conta."""
    fields = [task.title, task.description, task.priority, task.assignee]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()[:16]


def running(task: Any) -> bool:
    if not task.metadata.get("claim_id"):
        return False
    try:
        return float(task.metadata.get("claim_expires") or "inf") > time.time()
    except ValueError:
        return True


def ensure_free(task: Any, expected: str | None, claim_id: str = "") -> None:
    """``claim_id``: quem está executando o card pode completar a descrição dele."""
    if running(task) and not (claim_id and claim_id == task.metadata.get("claim_id")):
        raise CardBusy("Este card está em execução. Pare a execução antes de mexer nele.")
    if expected is not None and expected != revision(task):
        raise CardConflict("Este card mudou enquanto você o editava. Nada foi sobrescrito.")


def ensure_no_dependents(task_id: str, tasks: list[Any]) -> None:
    children = [task.id for task in tasks if task.parent_id == task_id]
    if children:
        raise CardBusy("Outros cards dependem deste: " + ", ".join(f"#{item}" for item in children) + ".")


def clean_changes(changes: dict[str, str | None]) -> dict[str, str]:
    """Só o que veio preenchido, já no formato gravado."""
    out = {key: value for key, value in changes.items() if value is not None}
    for key in ("title", "assignee"):
        if key in out:
            out[key] = re.sub(r"\s+", " ", out[key]).strip()
    if "title" in out and not out["title"]:
        raise WorkspaceError("O card precisa de um título.")
    if "priority" in out:
        out["priority"] = out["priority"].strip().lower()
        if out["priority"] not in PRIORITIES:
            raise WorkspaceError("Prioridade inválida.")
    if "description" in out:
        out["description"] = "\n".join(line.rstrip() for line in out["description"].splitlines()).strip()
    return out
