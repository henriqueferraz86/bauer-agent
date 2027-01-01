"""O autopilot visto do painel (plano 071, etapa 6): ligar, acompanhar, revisar, aplicar e descartar.

O trabalho acontece em uma cópia. Só ``apply`` escreve na pasta do projeto, e só depois
de conferir que ela não mudou desde a cópia.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import math
import os
import re
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

from .autopilot_run import (
    AutopilotRunError, ProjectRun, RunOrder, current_image, list_runs, model_accounts, request_stop, write_record,
)

logger = logging.getLogger("bauer.autopilot_panel")

_RUN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
_MODEL = re.compile(r"(?:chatgpt|openrouter):[\w./:@-]{1,120}")
_MAX_DIFF_BYTES = 400_000
_MAX_DIFF_LINES = 2000
#: Tetos por execução pelo painel; iguais aos da tela.
_MAX_COST_USD = 20
_MAX_REQUESTS = 500
#: Execuções já revisadas que ficam guardadas por projeto; as que esperam revisão nunca são apagadas.
_KEEP_REVIEWED = 20


class AutopilotConflict(AutopilotRunError):
    """O pedido não cabe no estado atual; nada foi alterado."""

    def __init__(self, message: str, files: list[str] | None = None) -> None:
        super().__init__(message)
        self.files = files or []


class AutopilotPanel:
    def __init__(self, root: str | Path, config_path: Callable[[], Path], *,
                 blocked: Callable[[], bool] = lambda: False, engine: str = "docker") -> None:
        self._root, self._config_path, self._blocked, self._engine = Path(root), config_path, blocked, engine
        self._lock = threading.Lock()

    # ── ligar e parar ────────────────────────────────────────────────────────
    def start(self, project: Path, fields: dict[str, Any]) -> dict[str, Any]:
        """Confere tudo antes de responder; o trabalho segue em segundo plano."""
        from .config_loader import load_config
        from .projects_registry import is_sensitive_dir

        if self._blocked():
            raise AutopilotConflict("O bloqueio geral do Bauer está ligado.")
        if is_sensitive_dir(project):
            raise AutopilotRunError("esta pasta é ampla demais para o autopilot")
        models = [str(fields.get(key) or "").strip() for key in ("main", "reserve")]
        models = list(dict.fromkeys(item for item in models if item))
        if not str(fields.get("main") or "").strip() or not all(_MODEL.fullmatch(item) for item in models):
            raise AutopilotRunError("escolha a conta e o modelo")
        minutes = _number(fields, "minutes", 15, whole=True)
        cost, requests = _number(fields, "max_cost_usd", 0.5), _number(fields, "max_requests", 60, whole=True)
        if not 0 < cost <= _MAX_COST_USD or not 1 <= requests <= _MAX_REQUESTS:
            raise AutopilotRunError(f"os limites vão até US$ {_MAX_COST_USD} e {_MAX_REQUESTS} pedidos")
        check = str(fields.get("check") or "").strip()
        if len(check) > 500:
            raise AutopilotRunError("o comando de conferência é longo demais")
        with self._lock:
            if self.running():
                raise AutopilotConflict("Já existe um autopilot em andamento. Espere ou pare o atual.")
            image = current_image()
            if not image:
                raise AutopilotRunError("não foi possível descobrir a imagem do Bauer")
            accounts = model_accounts(load_config(self._config_path()), models, minutes=int(minutes))
            order = RunOrder(project.resolve(), str(fields.get("goal") or "").strip(), accounts, minutes=int(minutes),
                             max_cost_usd=cost, check=check, max_requests=int(requests))
            run = ProjectRun(order, image=image, root=self._root, should_stop=self._blocked, engine=self._engine)
            run.prepare()
            self._prune(project)
            threading.Thread(target=run.execute, name="autopilot-run", daemon=True).start()
        return self.detail(run.id)

    def stop(self, run_id: str) -> dict[str, Any]:
        self._record(run_id)
        request_stop(self._root, run_id)
        return self.detail(run_id)

    def running(self) -> dict[str, Any] | None:
        return next((record for record in list_runs(self._root) if record.get("status") == "running"), None)

    # ── ver ──────────────────────────────────────────────────────────────────
    def project_view(self, project: Path) -> dict[str, Any]:
        mine = str(project.resolve())
        runs = list_runs(self._root)
        elsewhere = next((r for r in runs if r.get("status") == "running" and r.get("project") != mine), None)
        found = [view(record) for record in runs if record.get("project") == mine][:10]
        last = next((record for record in runs if record.get("project") == mine), {})
        return {
            "runs": found, "blocked": self._blocked(),
            "busy_elsewhere": Path(elsewhere["project"]).name if elsewhere else "",
            "secrets": sorted(p.name for p in project.glob(".env*") if p.is_file()
                              and not p.name.endswith((".example", ".sample", ".template"))),
            "last": {"models": last.get("accounts") or [], "limits": last.get("limits") or {},
                     "check": last.get("check_command") or ""},
        }

    def detail(self, run_id: str) -> dict[str, Any]:
        record = self._record(run_id)
        shown = view(record)
        if shown["review"] == "pending":
            shown["conflicts"] = self._conflicts(record, _pending(record))
        return shown

    def diff(self, run_id: str, name: str) -> dict[str, Any]:
        """O que muda em um arquivo, da pasta do projeto de hoje para o resultado."""
        from .privacy import redact_text

        record = self._record(run_id)
        kind = _kinds(record).get(name)
        if kind is None:
            raise FileNotFoundError(name)
        if name in (record.get("applied") or []):
            before = _read(_inside(self._folder(run_id) / "antes", name))
        else:
            before = _read(_inside(Path(record["project"]), name))
        after = None if kind == "deleted" else _read(_inside(self._folder(run_id) / "resultado", name))
        if after is None and kind != "deleted":
            return {"path": name, "kind": kind, "lines": [], "note": "O conteúdo não está mais guardado.", "sizes": []}
        sides = [data or b"" for data in (before, after)]
        if any(b"\0" in data[:8000] for data in sides) or sum(map(len, sides)) > _MAX_DIFF_BYTES:
            return {"path": name, "kind": kind, "lines": [], "note": "Arquivo binário ou grande demais para mostrar aqui.",
                    "sizes": [len(data) for data in sides]}
        old, new = (redact_text(data.decode("utf-8", errors="replace")).splitlines() for data in sides)
        lines = list(difflib.unified_diff(old, new, lineterm="", n=3))[2:]
        note = f"Mostrando as primeiras {_MAX_DIFF_LINES} linhas." if len(lines) > _MAX_DIFF_LINES else ""
        return {"path": name, "kind": kind, "lines": lines[:_MAX_DIFF_LINES], "note": note,
                "sizes": [len(data) for data in sides]}

    # ── aplicar e descartar ──────────────────────────────────────────────────
    def apply(self, run_id: str, files: list[str]) -> dict[str, Any]:
        """Leva os arquivos escolhidos para o projeto, todos ou nenhum."""
        with self._lock:
            record = self._record(run_id)
            pending = _pending(record)
            if record.get("status") == "running":
                raise AutopilotConflict("O autopilot ainda está trabalhando.")
            if not files or any(name not in pending for name in files):
                raise AutopilotConflict("Escolha arquivos que ainda esperam revisão.")
            if conflicts := self._conflicts(record, files):
                raise AutopilotConflict("A pasta do projeto mudou desde a cópia. Nada foi aplicado.", conflicts)
            self._write(record, files)
            record["applied"] = sorted({*(record.get("applied") or []), *files})
            record["reviewed_at"] = time.time()
            write_record(self._folder(run_id), record)
        return self.detail(run_id)

    def discard(self, run_id: str) -> dict[str, Any]:
        """Joga fora o que não foi aplicado; o registro da execução fica."""
        with self._lock:
            record = self._record(run_id)
            if record.get("status") == "running":
                raise AutopilotConflict("Pare o autopilot antes de descartar.")
            record.update(discarded=True, reviewed_at=time.time())
            write_record(self._folder(run_id), record)
            result = self._folder(run_id) / "resultado"
            for name in _pending({**record, "discarded": False}):
                _inside(result, name).unlink(missing_ok=True)
        return self.detail(run_id)

    def _conflicts(self, record: dict[str, Any], files: list[str]) -> list[str]:
        """Arquivos que mudaram na pasta original depois da cópia."""
        try:
            base = json.loads((self._folder(record["id"]) / "base.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return list(files)  # sem a base não há como garantir que nada será perdido
        root, found = Path(record["project"]), []
        for name in files:
            try:
                current = _read(_inside(root, name))
            except AutopilotRunError:
                found.append(name)
                continue
            if (None if current is None else hashlib.sha256(current).hexdigest()) != base.get(name):
                found.append(name)
        return found

    def _write(self, record: dict[str, Any], files: list[str]) -> None:
        root, folder, kinds = Path(record["project"]), self._folder(record["id"]), _kinds(record)
        new = {name: None if kinds[name] == "deleted" else _read(_inside(folder / "resultado", name)) for name in files}
        if missing := [name for name, data in new.items() if data is None and kinds[name] != "deleted"]:
            raise AutopilotConflict("O resultado guardado está incompleto. Nada foi aplicado.", missing)
        before = {name: _read(_inside(root, name)) for name in files}
        for name, data in before.items():
            if data is not None:
                saved = folder / "antes" / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_bytes(data)
        done: list[str] = []
        try:
            for name in files:
                done.append(name)
                _put(root, name, new[name])
        except OSError as exc:
            logger.warning("autopilot apply failed: %s", type(exc).__name__)
            broken = []
            for name in reversed(done):
                try:
                    _put(root, name, before[name])
                except OSError:
                    broken.append(name)
            if broken:
                raise AutopilotConflict("A gravação falhou e estes arquivos não voltaram ao que eram. "
                                        f"A cópia deles está em {folder / 'antes'}.", broken) from exc
            raise AutopilotConflict("A gravação falhou e tudo voltou ao que era.") from exc

    # ── apoio ────────────────────────────────────────────────────────────────
    def _folder(self, run_id: str) -> Path:
        return self._root / "autopilot-runs" / run_id

    def _record(self, run_id: str) -> dict[str, Any]:
        if not _RUN_ID.fullmatch(run_id):
            raise FileNotFoundError(run_id)
        try:
            return json.loads((self._folder(run_id) / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise FileNotFoundError(run_id) from exc

    def _prune(self, project: Path) -> None:
        mine = [r for r in list_runs(self._root) if r.get("project") == str(project.resolve())
                and r.get("status") != "running" and not _pending(r)]
        for record in mine[_KEEP_REVIEWED:]:
            if _RUN_ID.fullmatch(str(record.get("id"))):
                shutil.rmtree(self._folder(record["id"]), ignore_errors=True)


def view(record: dict[str, Any]) -> dict[str, Any]:
    """O que o painel mostra. O texto das tarefas veio do container e é mascarado."""
    from .core.ux import tool_phase
    from .privacy import redact_data, redact_text

    usage = dict(record.get("usage") or {})
    tool = str(usage.pop("last_tool", "") or "")
    pending = _pending(record)
    changed = sum(len(names) for names in (record.get("changes") or {}).values())
    if record.get("status") == "running":
        review = "running"
    elif pending:
        review = "pending"
    elif not changed:
        review = "empty"
    else:
        review = "applied" if record.get("applied") else "discarded"
    return {
        "id": record.get("id"), "goal": redact_text(record.get("goal")), "status": record.get("status"),
        "reason": redact_text(record.get("reason")), "partial": bool(record.get("partial")), "review": review,
        "models": record.get("accounts") or record.get("models") or [], "limits": record.get("limits") or {},
        "usage": usage, "stage": record.get("stage") or "", "activity": tool_phase(tool).label if tool else "",
        "stopping": bool(record.get("stopping")), "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"), "tasks": redact_data(record.get("tasks") or []),
        "check": redact_data(record.get("check")), "files": [{"path": name, "kind": kind, "pending": name in pending}
                                                            for name, kind in sorted(_kinds(record).items())],
        "applied": record.get("applied") or [], "conflicts": [],
    }


def model_options(config: Any) -> dict[str, Any]:
    """Modelos para escolher. O da assinatura vem do que a conta aceita."""
    from .auth import AuthManager

    chatgpt: list[str] = []
    token = AuthManager().store.load("openai")
    ready = bool(token and token.access_token and not token.api_key)
    if ready and token:
        from .chatgpt_backend import discover_models

        try:
            chatgpt = discover_models(token.access_token, token.extra.get("chatgpt_account_id") or None)
        except Exception as exc:  # noqa: BLE001 - sem a lista ainda dá para digitar o nome
            logger.warning("chatgpt models unavailable: %s", type(exc).__name__)
    key = os.environ.get("OPENROUTER_API_KEY", "") or str(getattr(getattr(config, "openrouter", None), "api_key", "") or "")
    model = getattr(config, "model", None)
    current = [str(model.name)] if model is not None and getattr(model, "provider", "") == "openrouter" else []
    return {"chatgpt": {"ready": ready, "models": chatgpt}, "openrouter": {"ready": bool(key), "models": current}}


def _number(fields: dict[str, Any], key: str, default: float, *, whole: bool = False) -> float:
    value = fields.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or whole and value != int(value):
        raise AutopilotRunError("os limites precisam ser números")
    return value


def _kinds(record: dict[str, Any]) -> dict[str, str]:
    return {name: kind for kind, names in (record.get("changes") or {}).items() for name in names}


def _pending(record: dict[str, Any]) -> list[str]:
    if record.get("discarded") or record.get("status") == "running":
        return []
    applied = set(record.get("applied") or [])
    return sorted(name for name in _kinds(record) if name not in applied)


def _inside(root: Path, name: str) -> Path:
    """Caminho dentro do projeto, sem passar por atalho: um deles levaria a gravação para fora."""
    parts = PurePosixPath(name).parts
    if not parts or name.startswith("/") or ".." in parts or "\\" in name or ":" in parts[0]:
        raise AutopilotRunError("caminho inválido no resultado")
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise AutopilotRunError("o caminho passa por um atalho")
    if path.is_dir():
        raise AutopilotRunError("há uma pasta no lugar do arquivo")
    return path


def _read(path: Path) -> bytes | None:
    """Conteúdo, ou ``None`` se não existe. Outro erro sobe: não pode passar por ausência."""
    try:
        return path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _put(root: Path, name: str, data: bytes | None) -> None:
    path = _inside(root, name)
    if data is None:
        path.unlink(missing_ok=True)
        return
    created = [folder for folder in [path, *path.parents] if folder != root and root in folder.parents and not folder.exists()]
    path.parent.mkdir(parents=True, exist_ok=True)
    # Grava por cima, sem trocar o arquivo: dono e permissões continuam os do projeto.
    path.write_bytes(data)
    if created and hasattr(os, "chown"):
        owner = root.stat()
        for item in created:
            try:
                os.chown(item, owner.st_uid, owner.st_gid)
            except OSError:
                logger.debug("autopilot: owner kept for %s", item.name)
