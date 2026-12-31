"""Workspace Manager do Bauer Agent (Fase 6).

Gerencia arquivos de projeto dentro do workspace:
  PROJECT.md — descrição e contexto do projeto
  TASKS.md   — lista de tarefas com status auditável

Regras:
  - Nenhuma tarefa é deletada (apenas muda status)
  - IDs são sequenciais e imutáveis após criação
  - Todo status change fica registrado no arquivo (sem logs separados)
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar, cast

from . import card_edit
from .task_file import TaskFileLock, read_board, write_board
from .workspace_errors import WorkspaceError as WorkspaceError

_F = TypeVar("_F", bound=Callable[..., Any])

_VALID_STATUSES = {"TODO", "READY", "IN_PROGRESS", "DONE", "BLOCKED", "FAILED"}
_HEADING_RE = re.compile(r"^## \[([A-Z_]+)\] (.+)$")
_ID_RE = re.compile(r"^id:\s*(\d+)\s*$")
_META_KEYS = {
    "priority",
    "assignee",
    "parent",
    "dispatch",
    "claim_id",
    "claim_expires",
    "claimed_by",
    "run_id",
    "worker_pid",
    "supervisor_pid",
    "heartbeat_at",
    "queued_at",
    "attempts",
    "max_retries",
    "max_runtime_seconds",
    "last_error",
    "log",
    "lane",
    "capability",
    "agent",
    "orchestration_run",
    "orchestration_step",
    "orchestration_backend",
    "orchestration_dispatch_run",
    "automation_job",
    "automation_run",
    "automation_schedule",
    "automation_name",
    "goal_id",
    "step_key",
    "autopilot_mission",
    "gate_receipt",
    "budget_max_cost_usd",
    "budget_max_minutes",
    "budget_max_tool_calls",
    "max_cost_usd",
    "max_tool_calls",
}


@dataclass
class Task:
    id: str       # zero-padded, e.g. "001"
    status: str   # TODO | READY | IN_PROGRESS | DONE | BLOCKED | FAILED
    title: str
    description: str = ""
    spec_id: str = ""   # ID do spec vinculado (vazio = sem spec)
    priority: str = "medium"
    assignee: str = ""
    parent_id: str = ""
    created_at: str = ""
    comments: list[dict[str, str]] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)


class _BoardLock(TaskFileLock):
    error = WorkspaceError


def _locked(method: _F) -> _F:
    """Ler e regravar o quadro sob a mesma trava do dispatcher."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        with _BoardLock(self.workspace / "TASKS.md.lock"):
            return method(self, *args, **kwargs)
    return cast(_F, wrapper)


class WorkspaceManager:
    """Gerencia PROJECT.md e TASKS.md dentro do workspace.

    Usage:
        wm = WorkspaceManager(workspace=Path("workspace"))
        wm.init_project("MeuApp", "Descrição do projeto")
        task = wm.add_task("Implementar login")
        wm.update_task_status("001", "IN_PROGRESS")
    """

    def __init__(self, workspace: str | Path = "workspace"):
        self.workspace = Path(workspace).resolve()
        self.tasks_file = self.workspace / "TASKS.md"
        self.project_file = self.workspace / "PROJECT.md"

    # --- inicialização -------------------------------------------------------

    @_locked
    def init_project(self, name: str, description: str = "") -> list[Path]:
        """Cria workspace/ e arquivos de projeto. Nunca sobrescreve existentes."""
        self.workspace.mkdir(parents=True, exist_ok=True)
        created: list[Path] = []

        if not self.project_file.exists():
            ts = _today()
            self.project_file.write_text(
                f"# Projeto: {name}\n\n"
                f"criado: {ts}\n\n"
                f"## Descricao\n\n{description.strip() or 'Sem descricao.'}\n\n---\n",
                encoding="utf-8",
            )
            created.append(self.project_file)

        if not self.tasks_file.exists():
            write_board(
                self.tasks_file,
                "# TASKS.md — Tarefas do projeto\n\n"
                "Status validos: TODO | READY | IN_PROGRESS | DONE | BLOCKED | FAILED\n\n---\n",
            )
            created.append(self.tasks_file)

        return created

    # --- tarefas -------------------------------------------------------------

    @_locked
    def add_task(
        self,
        title: str,
        description: str = "",
        spec_id: str = "",
        status: str = "READY",
        priority: str = "medium",
        assignee: str = "",
        parent_id: str = "",
        metadata: dict[str, str | int | None] | None = None,
    ) -> Task:
        """Adiciona tarefa ao TASKS.md. ID é sequencial e imutável.

        Args:
            title: Título da tarefa.
            description: Descrição opcional.
            spec_id: ID do spec vinculado (vazio = sem spec). Quando definido,
                     escreve `spec: <id>` no bloco — o agent usa isso para
                     carregar o contrato automaticamente.
        """
        status = status.upper().strip()
        if status not in _VALID_STATUSES:
            raise WorkspaceError(
                f"Status invalido: '{status}'. "
                f"Validos: {', '.join(sorted(_VALID_STATUSES))}"
            )

        if not self.tasks_file.exists():
            self.init_project("Projeto")

        title = _single_line(title)
        task_id = self._next_id()
        ts = _today()

        priority = (priority or "medium").strip().lower()
        assignee = assignee.strip()
        parent_id = _normalize_task_id(parent_id) if parent_id.strip() else ""

        block = f"\n## [{status}] {title}\nid: {task_id}\ncriado: {ts}\n"
        if priority:
            block += f"priority: {priority}\n"
        if assignee:
            block += f"assignee: {assignee}\n"
        if parent_id:
            block += f"parent: {parent_id}\n"
        if spec_id.strip():
            block += f"spec: {spec_id.strip()}\n"
        extra_metadata: dict[str, str] = {}
        for key, value in (metadata or {}).items():
            meta_key = str(key).strip().lower()
            if meta_key in {"priority", "assignee", "parent", "spec", "id", "criado"}:
                continue
            if meta_key not in _META_KEYS or value is None:
                continue
            meta_value = _single_line(str(value))
            if meta_value:
                extra_metadata[meta_key] = meta_value
                block += f"{meta_key}: {meta_value}\n"
        if description.strip():
            block += f"\n{escape_description(description)}\n"
        block += "\n---\n"

        write_board(self.tasks_file, read_board(self.tasks_file) + block)

        task = Task(
            id=task_id,
            status=status,
            title=title,
            description=description,
            spec_id=spec_id,
            priority=priority,
            assignee=assignee,
            parent_id=parent_id,
            created_at=ts,
            metadata=extra_metadata,
        )
        self._append_event_safe(
            task.id,
            "task.created",
            actor="workspace",
            status_to=task.status,
            message=task.title,
            metadata={
                "priority": task.priority,
                "assignee": task.assignee,
                "parent_id": task.parent_id,
                "spec_id": task.spec_id,
            },
        )
        return task

    def list_tasks(self) -> list[Task]:
        """Lê e retorna todas as tarefas do TASKS.md."""
        if not self.tasks_file.exists():
            return []

        text = read_board(self.tasks_file)
        tasks: list[Task] = []
        current_status: str | None = None
        current_title: str | None = None
        current_id: str | None = None
        desc_lines: list[str] = []

        current_spec_id: str | None = None
        current_priority: str = "medium"
        current_assignee: str = ""
        current_parent_id: str = ""
        current_created_at: str = ""
        current_comments: list[dict[str, str]] = []
        current_metadata: dict[str, str] = {}

        for line in text.splitlines():
            hm = _HEADING_RE.match(line)
            if hm:
                # Salva tarefa anterior se completa
                if current_id:
                    tasks.append(Task(
                        id=current_id,
                        status=current_status,  # type: ignore[arg-type]
                        title=current_title,    # type: ignore[arg-type]
                        description="\n".join(desc_lines).strip(),
                        spec_id=current_spec_id or "",
                        priority=current_priority or "medium",
                        assignee=current_assignee,
                        parent_id=current_parent_id,
                        created_at=current_created_at,
                        comments=list(current_comments),
                        metadata=dict(current_metadata),
                    ))
                current_status, current_title = hm.group(1), hm.group(2)
                current_id = None
                current_spec_id = None
                current_priority = "medium"
                current_assignee = ""
                current_parent_id = ""
                current_created_at = ""
                current_comments = []
                current_metadata = {}
                desc_lines = []
                continue

            if current_status is not None:
                id_m = _ID_RE.match(line)
                if id_m:
                    current_id = id_m.group(1).zfill(3)
                    continue
                if line.startswith("criado:"):
                    current_created_at = line[7:].strip()
                    continue
                # Parseia campo spec:
                if line.startswith("spec:"):
                    current_spec_id = line[5:].strip()
                    continue
                key, sep, value = line.partition(":")
                if sep and key.strip().lower() in _META_KEYS:
                    meta_key = key.strip().lower()
                    meta_value = value.strip()
                    current_metadata[meta_key] = meta_value
                    if meta_key == "priority":
                        current_priority = meta_value or "medium"
                    elif meta_key == "assignee":
                        current_assignee = meta_value
                    elif meta_key == "parent":
                        current_parent_id = _normalize_task_id(meta_value) if meta_value else ""
                    continue
                if line.startswith("comment:"):
                    current_comments.append(_parse_comment(line[8:].strip()))
                    continue
                if line.strip() != "---":
                    desc_lines.append(_unescape_line(line.rstrip()))

        if current_id:
            tasks.append(Task(
                id=current_id,
                status=current_status,  # type: ignore[arg-type]
                title=current_title,    # type: ignore[arg-type]
                description="\n".join(desc_lines).strip(),
                spec_id=current_spec_id or "",
                priority=current_priority or "medium",
                assignee=current_assignee,
                parent_id=current_parent_id,
                created_at=current_created_at,
                comments=list(current_comments),
                metadata=dict(current_metadata),
            ))

        return tasks

    @_locked
    def update_task_status(self, task_id: str, new_status: str) -> Task:
        """Atualiza o status de uma tarefa. ID e título são imutáveis."""
        task_id = _normalize_task_id(task_id)
        new_status = new_status.upper().strip()
        if new_status not in _VALID_STATUSES:
            raise WorkspaceError(
                f"Status invalido: '{new_status}'. "
                f"Validos: {', '.join(sorted(_VALID_STATUSES))}"
            )
        if not self.tasks_file.exists():
            raise WorkspaceError("TASKS.md nao encontrado. Rode: bauer project init")

        text = read_board(self.tasks_file)

        # Encontra heading seguido imediatamente pelo id: TASK_ID
        pattern = re.compile(
            r"(## \[[A-Z_]+\] [^\n]+\n)(id:\s*" + re.escape(task_id) + r"\b)",
            re.MULTILINE,
        )
        m = pattern.search(text)
        if not m:
            raise WorkspaceError(f"Tarefa '{task_id}' nao encontrada em TASKS.md.")

        old_heading = m.group(1)
        old_status_match = re.search(r"\[([A-Z_]+)\]", old_heading)
        old_status = old_status_match.group(1) if old_status_match else ""
        new_heading = re.sub(r"\[[A-Z_]+\]", f"[{new_status}]", old_heading)
        new_text = text[: m.start(1)] + new_heading + text[m.start(1) + len(old_heading) :]
        write_board(self.tasks_file, new_text)

        for t in self.list_tasks():
            if t.id == task_id:
                if old_status != new_status:
                    self._append_event_safe(
                        t.id,
                        "task.status_changed",
                        actor="workspace",
                        status_from=old_status,
                        status_to=new_status,
                        message=f"{old_status} -> {new_status}".strip(" ->"),
                    )
                return t
        raise WorkspaceError(f"Erro interno: tarefa '{task_id}' nao encontrada apos update.")

    def update_task_metadata(
        self,
        task_id: str,
        *,
        priority: str | None = None,
        assignee: str | None = None,
        parent_id: str | None = None,
        metadata: dict[str, str | int | None] | None = None,
    ) -> Task:
        """Atualiza metadados opcionais de uma tarefa no TASKS.md."""
        updates: dict[str, str] = {}
        if priority is not None:
            updates["priority"] = priority.strip().lower()
        if assignee is not None:
            updates["assignee"] = assignee.strip()
        if parent_id is not None:
            updates["parent"] = _normalize_task_id(parent_id) if parent_id.strip() else ""
        for key, value in (metadata or {}).items():
            meta_key = str(key).strip().lower()
            if meta_key not in _META_KEYS:
                continue
            updates[meta_key] = "" if value is None else _single_line(str(value))
        if not updates:
            return self.get_task(task_id)

        def _apply(block: str) -> str:
            return _upsert_metadata(block, updates)

        task = self._modify_task_block(task_id, _apply)
        self._append_event_safe(
            task.id,
            "task.metadata_updated",
            actor="workspace",
            message="Metadata updated",
            metadata={"keys": sorted(updates)},
        )
        return task

    def add_task_comment(self, task_id: str, text: str, author: str = "agent") -> Task:
        """Adiciona um comentario auditavel dentro do bloco da tarefa."""
        comment = _single_line(text)
        if not comment:
            raise WorkspaceError("Comentario vazio.")
        author = _single_line(author or "agent")
        line = f"comment: {_now_iso()} | {author} | {comment}"

        def _apply(block: str) -> str:
            lines = block.splitlines()
            insert_at = len(lines)
            for idx in range(len(lines) - 1, -1, -1):
                if lines[idx].strip() == "---":
                    insert_at = idx
                    break
            lines.insert(insert_at, line)
            return "\n".join(lines) + ("\n" if block.endswith("\n") else "")

        task = self._modify_task_block(task_id, _apply)
        self._append_event_safe(
            task.id,
            "task.commented",
            actor=author,
            message=comment,
        )
        return task

    def _next_id(self) -> str:
        """Número nunca usado: o de um card excluído misturaria os dois históricos."""
        used = [task.id for task in self.list_tasks()] + [item["id"] for item in self._trash().trash_list()]
        return str(max((int(item) for item in used if item.isdigit()), default=0) + 1).zfill(3)

    def _trash(self) -> Any:
        from .kanban_store import KanbanStore

        return KanbanStore(self.workspace)

    @_locked
    def edit_task(
        self, task_id: str, *, title: str | None = None, description: str | None = None,
        priority: str | None = None, assignee: str | None = None,
        expected_revision: str | None = None, actor: str = "usuario", claim_id: str = "",
    ) -> Task:
        """Troca o que a pessoa edita. Com ``expected_revision``, não passa por cima de outra mudança."""
        task = self.get_task(task_id)
        changes = card_edit.clean_changes(
            {"title": title, "description": description, "priority": priority, "assignee": assignee})
        card_edit.ensure_free(task, expected_revision, claim_id)
        before = {key: getattr(task, key) for key, value in changes.items() if getattr(task, key) != value}
        if not before:
            return task

        def _apply(block: str) -> str:
            if "title" in before:
                heading, rest = block.split("\n", 1)
                block = f"{heading[:heading.index(']') + 1]} {changes['title']}\n{rest}"
            fields: dict[str, str] = {key: changes[key] for key in ("priority", "assignee") if key in before}
            block = _upsert_metadata(block, fields) if fields else block
            return _replace_description(block, changes["description"]) if "description" in before else block

        edited = self._modify_task_block(task.id, _apply)
        self._append_event_safe(task.id, "task.edited", actor=actor, message=", ".join(before), metadata={"previous": before})
        return edited

    @_locked
    def delete_task(self, task_id: str, *, expected_revision: str | None = None, actor: str = "usuario") -> Task:
        """Manda para a lixeira. O card sai do quadro só depois de estar guardado."""
        task = self.get_task(task_id)
        card_edit.ensure_free(task, expected_revision)
        card_edit.ensure_no_dependents(task.id, self.list_tasks())
        text = read_board(self.tasks_file)
        start, end = _find_task_block_span(text, task.id)
        self._trash().trash_put(task.id, title=task.title, status=task.status, block=text[start:end])
        write_board(self.tasks_file, text[:start] + text[end:])
        self._append_event_safe(task.id, "task.deleted", actor=actor, message=task.title)
        return task

    def list_trash(self) -> list[dict[str, str]]:
        on_board = {task.id for task in self.list_tasks()}
        return [{key: item[key] for key in ("id", "title", "status", "deleted_at")}
                for item in self._trash().trash_list() if item["id"] not in on_board]

    @_locked
    def restore_task(self, task_id: str, *, actor: str = "usuario") -> Task:
        task_id = _normalize_task_id(task_id)
        trash = self._trash()
        item = next((row for row in trash.trash_list() if row["id"] == task_id), None)
        if item is None:
            raise WorkspaceError("Este card não está na lixeira.")
        if not any(task.id == task_id for task in self.list_tasks()):
            write_board(self.tasks_file, read_board(self.tasks_file).rstrip("\n") + "\n\n" + item["block"].strip() + "\n")
        trash.trash_remove(task_id)
        self._append_event_safe(task_id, "task.restored", actor=actor, message=item["title"])
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> Task:
        """Retorna uma tarefa por ID, aceitando '001' ou alias 'T0001'."""
        task_id = _normalize_task_id(task_id)
        for task in self.list_tasks():
            if task.id == task_id:
                return task
        raise WorkspaceError(f"Tarefa '{task_id}' nao encontrada em TASKS.md.")

    def get_project_info(self) -> str:
        """Retorna o conteúdo do PROJECT.md."""
        if not self.project_file.exists():
            return "[PROJECT.md nao encontrado — rode: bauer project init]"
        return self.project_file.read_text(encoding="utf-8")


    @_locked
    def _modify_task_block(self, task_id: str, apply) -> Task:  # type: ignore[no-untyped-def]
        task_id = _normalize_task_id(task_id)
        if not self.tasks_file.exists():
            raise WorkspaceError("TASKS.md nao encontrado. Rode: bauer project init")

        text = read_board(self.tasks_file)
        start, end = _find_task_block_span(text, task_id)
        new_block = apply(text[start:end])
        write_board(self.tasks_file, text[:start] + new_block + text[end:])
        return self.get_task(task_id)

    def _append_event_safe(
        self,
        task_id: str,
        event_type: str,
        *,
        actor: str = "workspace",
        status_from: str = "",
        status_to: str = "",
        run_id: str = "",
        message: str = "",
        metadata: dict | None = None,
    ) -> None:
        """Record operational history without making TASKS.md depend on SQLite."""
        try:
            from .kanban_store import KanbanStore

            KanbanStore(self.workspace).append_event(
                task_id,
                event_type,
                actor=actor,
                status_from=status_from,
                status_to=status_to,
                run_id=run_id,
                message=message,
                metadata=metadata or {},
            )
        except Exception:
            # TASKS.md remains the source projection even if the sidecar is unavailable.
            return


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _normalize_task_id(task_id: str) -> str:
    raw = str(task_id).strip()
    if raw.upper().startswith("T") and raw[1:].isdigit():
        raw = raw[1:]
    if raw.isdigit():
        return str(int(raw)).zfill(3)
    return raw.zfill(3)


def _single_line(value: str) -> str:
    return re.sub(r"\s+", " ", str(value)).strip()


def _parse_comment(value: str) -> dict[str, str]:
    parts = [p.strip() for p in value.split("|", 2)]
    if len(parts) == 3:
        return {"at": parts[0], "author": parts[1], "text": parts[2]}
    return {"at": "", "author": "", "text": value.strip()}


def _is_reserved(line: str) -> bool:
    """A linha seria lida como parte do quadro, e não como texto da descrição."""
    key, sep, _ = line.partition(":")
    return (line.strip() == "---" or _HEADING_RE.match(line) is not None
            or bool(sep) and key.strip().lower() in _META_KEYS | {"id", "criado", "spec", "comment"})


def escape_description(text: str) -> str:
    """Descrição pronta para o ``TASKS.md``: linha que o quadro entenderia ganha uma barra."""
    lines = [line.rstrip() for line in text.strip().splitlines()]
    return "\n".join("\\" + line if _is_reserved(line.lstrip("\\")) else line for line in lines)


def _unescape_line(line: str) -> str:
    return line[1:] if line.startswith("\\") and _is_reserved(line.lstrip("\\")) else line


def _replace_description(block: str, description: str) -> str:
    heading, *rest = block.splitlines()
    fields = [line for line in rest if _is_reserved(line) and line.strip() != "---"]
    comments = [line for line in fields if line.startswith("comment:")]
    out = [heading, *(line for line in fields if not line.startswith("comment:"))]
    if description.strip():
        out += ["", escape_description(description)]
    return "\n".join([*out, *comments, "", "---"]) + "\n\n"


def _find_task_block_span(text: str, task_id: str) -> tuple[int, int]:
    headings = list(re.finditer(r"^## \[[A-Z_]+\] .+$", text, re.MULTILINE))
    for idx, heading in enumerate(headings):
        start = heading.start()
        end = headings[idx + 1].start() if idx + 1 < len(headings) else len(text)
        block = text[start:end]
        if re.search(r"^id:\s*" + re.escape(task_id) + r"\s*$", block, re.MULTILINE):
            return start, end
    raise WorkspaceError(f"Tarefa '{task_id}' nao encontrada em TASKS.md.")


def _upsert_metadata(block: str, updates: dict[str, str]) -> str:
    lines = block.splitlines()
    for field_name, value in updates.items():
        prefix = f"{field_name}:"
        found_idx: int | None = None
        for idx, line in enumerate(lines):
            if line.lower().startswith(prefix):
                found_idx = idx
                break

        if found_idx is not None:
            if value:
                lines[found_idx] = f"{field_name}: {value}"
            else:
                del lines[found_idx]
            continue

        if not value:
            continue

        insert_at = 1
        for idx, line in enumerate(lines):
            lower = line.lower()
            if (
                lower.startswith("id:")
                or lower.startswith("criado:")
                or lower.startswith("spec:")
                or any(lower.startswith(f"{meta_key}:") for meta_key in _META_KEYS)
            ):
                insert_at = idx + 1
        lines.insert(insert_at, f"{field_name}: {value}")

    return "\n".join(lines) + ("\n" if block.endswith("\n") else "")
