"""O que o painel mostra do quadro: a visão geral e um card aberto."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .card_edit import revision, running
from .privacy import redact_data, redact_text

MAX_EVENTS = 50
MAX_RUNS = 10


def board_view(tasks: list[Any], workspace: str | Path, live: Callable[[str], dict[str, str]] | None = None,
               auto: dict[str, Any] | None = None) -> dict[str, Any]:
    moved = _last_moves(workspace)
    columns: dict[str, list[dict[str, Any]]] = {}
    for task in tasks:
        meta = getattr(task, "metadata", None)
        comments = getattr(task, "comments", None)
        card = {
            "id": getattr(task, "id", ""),
            "title": redact_text(getattr(task, "title", "")),
            "status": getattr(task, "status", ""),
            "priority": getattr(task, "priority", "medium"),
            "assignee": getattr(task, "assignee", ""),
            "comments": len(comments) if isinstance(comments, list) else 0,
            "moved_at": moved.get(str(getattr(task, "id", "")), ""),
            "has_error": bool(meta.get("last_error")) if isinstance(meta, dict) else False,
            "queued": queued(task),
            "live": live(task.id) if live and getattr(task, "status", "") == "IN_PROGRESS" else {},
        }
        columns.setdefault(str(card["status"] or "TODO"), []).append(card)
    revision = hashlib.sha256(json.dumps([columns, auto], sort_keys=True, default=str).encode()).hexdigest()[:16]
    return {"columns": columns, "total": len(tasks), "revision": revision, "auto": auto}


def card_view(task: Any, workspace: str | Path) -> dict[str, Any]:
    meta = task.metadata or {}
    events, runs = _history(workspace, task.id)
    # Mascarado aqui significa que salvar o campo trocaria o original pela máscara.
    masked = [key for key in ("title", "description", "assignee") if redact_data(getattr(task, key)) != getattr(task, key)]
    return {"revision": revision(task), "masked": masked, "running": running(task), "queued": queued(task), **redact_data({
        "id": task.id, "title": task.title, "status": task.status, "description": task.description,
        "priority": task.priority, "assignee": task.assignee, "parent_id": task.parent_id, "spec_id": task.spec_id,
        "created_at": task.created_at, "last_error": str(meta.get("last_error") or ""),
        "comments": [{"at": str(item.get("at") or ""), "author": str(item.get("author") or ""),
                      "text": str(item.get("text") or "")} for item in task.comments],
        "events": events, "runs": runs,
    })}


def queued(task: Any) -> bool:
    meta = getattr(task, "metadata", None)
    return isinstance(meta, dict) and task.status == "READY" and bool(meta.get("queued_at"))


def approval_view(records: list[Any], session_id: str, run_id: str, status: str, since: str = "") -> dict[str, str] | None:
    """O pedido de aprovação que segura este card: o aberto ou, com o card bloqueado, o que venceu na última execução."""
    mine = [item for item in records if item.session_id == session_id]
    if run_id:
        mine = [item for item in mine if item.run_id == run_id and item.status == "pending"]
    elif status == "BLOCKED":
        mine = [item for item in mine[-1:] if item.status == "expired" and item.created_at >= since]
    else:
        return None
    if not mine:
        return None
    item = mine[-1]
    shown = "\n".join(f"{key}: {value}" for key, value in item.payload.items() if value not in ("", None))
    return redact_data({"id": item.id, "status": item.status, "tool": item.tool_name, "reason": item.reason, "action": shown[:2000]})


def _last_moves(workspace: str | Path) -> dict[str, str]:
    from .kanban_store import KanbanStore

    store = KanbanStore(workspace)
    try:
        return store.last_moves() if store.db_path.exists() else {}
    except sqlite3.Error:  # histórico é acessório; o quadro não depende dele
        return {}


def _history(workspace: str | Path, task_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from .kanban_store import KanbanStore

    store = KanbanStore(workspace)
    if not store.db_path.exists():  # abrir criaria a pasta no projeto só por alguém olhar o card
        return [], []
    events = [
        {"at": e.at, "type": e.event_type, "actor": e.actor, "from": e.status_from, "to": e.status_to, "message": e.message}
        for e in store.list_events(task_id=task_id, limit=MAX_EVENTS) if e.event_type != "task.metadata_updated"
    ]
    runs = [
        {"status": r.status, "started_at": r.started_at, "finished_at": r.finished_at, "summary": r.summary, "error": r.error}
        for r in store.list_runs(task_id=task_id, limit=MAX_RUNS)
    ]
    return events, runs
