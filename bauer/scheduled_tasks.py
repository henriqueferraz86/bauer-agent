"""Tarefas agendadas do painel: um pedido em texto que o Bauer executa na hora marcada.

Guarda e histórico são os do ``AutomationStore``; a execução é um turno completo
do chat. Ninguém está olhando nessa hora, então ação sensível espera a decisão no
painel, como na porta MCP. Pasta do projeto, modelo automático, custo e
kill-switch são os do próprio chat.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .automation_store import AutomationJob, AutomationStore, next_run_after, parse_schedule

logger = logging.getLogger("bauer.scheduled_tasks")

#: Projeto explícito "nenhum": sem isto o turno cairia no projeto ativo do painel.
NO_PROJECT = "-"
TICK_SECONDS = 20.0
MIN_INTERVAL_SECONDS = 300
MAX_TASKS = 50
MAX_RUNNING = 2
MAX_PROMPT_CHARS = 8000
KEEP_RUNS = 50
#: Atraso tolerado (Bauer reiniciando). Além disso a execução é registrada como perdida.
LATE_SECONDS = 3600
#: Falhas seguidas até a tarefa se pausar, para não gastar todo dia com o mesmo erro.
MAX_FAILURES = 5

#: Dentro de uma tarefa agendada não se cria outra: o texto costuma dizer "todo dia…".
IN_SCHEDULED_RUN: ContextVar[bool] = ContextVar("bauer_in_scheduled_run", default=False)


class ScheduledTaskError(ValueError):
    """Pedido inválido; a mensagem pode ser mostrada."""


@dataclass(frozen=True)
class Backend:
    """O que o serve empresta ao agendador."""

    # (mensagem, sessão, projeto, avisa_run_id) -> resposta final; levanta em falha.
    run_turn: Callable[[str, str, str | None, Callable[[str], None]], str]
    run_status: Callable[[str], str | None]
    projects: Callable[[], list[dict[str, Any]]]
    kill_switch: Callable[[], bool]


def default_timezone() -> str:
    return os.environ.get("BAUER_TIMEZONE", "").strip() or os.environ.get("TZ", "").strip() or "UTC"


class ScheduledTasks:
    def __init__(self, root: str | Path, backend: Backend, *, clock: Callable[[], datetime] | None = None) -> None:
        self._store = AutomationStore(root)
        self._backend = backend
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._running: dict[str, str] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ── ciclo de vida ────────────────────────────────────────────────────────
    def start(self) -> None:
        if self._thread is None:
            self._close_interrupted()
            self._thread = threading.Thread(target=self._loop, name="bauer-scheduled-tasks", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - um erro não pode parar as próximas tarefas
                logger.error("scheduled tick failed: %s", type(exc).__name__)
            self._stop.wait(TICK_SECONDS)

    def _close_interrupted(self) -> None:
        for run in self._store.list_runs(limit=500):
            if run.status == "running":
                self._store.update_run(run.run_id, status="failed", error="Interrompida: o Bauer reiniciou durante a execução.")

    # ── agenda ───────────────────────────────────────────────────────────────
    def create(self, *, name: str, prompt: str, schedule: str, project: str = "", tz: str = "") -> dict[str, Any]:
        if IN_SCHEDULED_RUN.get():
            raise ScheduledTaskError("Uma tarefa agendada não pode criar outra.")
        name, prompt = " ".join(name.split()), prompt.strip()
        if not name or len(name) > 80 or not name.isprintable():
            raise ScheduledTaskError("Dê um nome de até 80 caracteres.")
        if not prompt or len(prompt) > MAX_PROMPT_CHARS:
            raise ScheduledTaskError(f"Descreva o que fazer, em até {MAX_PROMPT_CHARS} caracteres.")
        project_id = self._project_id(project)
        zone = tz.strip() or default_timezone()
        now = self._clock().isoformat()
        try:
            parsed = parse_schedule(schedule, timezone_name=zone)
            first = next_run_after(parsed, after=now)
            if parsed["type"] == "once" and first <= now:
                raise ScheduledTaskError("Esse horário já passou.")
            if parsed["type"] != "once":
                second = next_run_after(parsed, after=first)
                if datetime.fromisoformat(second) - datetime.fromisoformat(first) < timedelta(seconds=MIN_INTERVAL_SECONDS):
                    raise ScheduledTaskError("O intervalo mínimo é de 5 minutos.")
        except ScheduledTaskError:
            raise
        except ValueError as exc:
            raise ScheduledTaskError(
                "Horário não reconhecido. Exemplos: 'daily 09:00', 'weekly mon,fri 18:30', 'every 2h', "
                "'at 2027-01-31T10:00'.") from exc
        with self._lock:
            existing = self._store.list_jobs(limit=MAX_TASKS + 1)
            if len(existing) >= MAX_TASKS:
                raise ScheduledTaskError(f"Limite de {MAX_TASKS} tarefas agendadas.")
            if any(job.name.casefold() == _key(name) for job in existing):
                raise ScheduledTaskError(f"Já existe uma tarefa chamada '{name}'.")
            job = self._store.create_job(
                name=name, prompt=prompt, schedule=schedule, schedule_data=parsed, next_run_at=first,
                metadata={"title": name, "project_id": project_id, "failures": 0})
        return self._describe(job)

    def list(self, *, runs: int = 5) -> dict[str, Any]:
        names = {str(p.get("id")): str(p.get("name") or "") for p in self._backend.projects()}
        return {
            "active": self.active, "blocked": self._backend.kill_switch(), "timezone": default_timezone(),
            "tasks": [self._describe(job, names=names, runs=runs) for job in self._store.list_jobs(limit=MAX_TASKS)],
        }

    def pause(self, task: str) -> dict[str, Any]:
        return self._describe(self._update(task, status="paused"))

    def resume(self, task: str) -> dict[str, Any]:
        job = self._job(task)
        following = next_run_after(job.schedule, after=self._clock())
        if job.schedule.get("type") == "once" and following <= self._clock().isoformat():
            raise ScheduledTaskError("O horário desta tarefa já passou; crie outra ou use 'rodar agora'.")
        return self._describe(self._update(task, status="active", next_run_at=following,
                                           metadata={"failures": 0, "paused_reason": ""}))

    def delete(self, task: str) -> None:
        self._store.delete_job(self._job(task).job_id)

    def run_now(self, task: str) -> dict[str, Any]:
        job = self._job(task)
        if self._backend.kill_switch():
            raise ScheduledTaskError("O bloqueio geral do Bauer está ligado.")
        if not self._begin(job, due=self._clock(), manual=True):
            raise ScheduledTaskError("Esta tarefa já está rodando, ou há tarefas demais em andamento.")
        return self._describe(job)

    def tick(self) -> None:
        if self._backend.kill_switch():
            return
        now = self._clock()
        for job in self._store.due_jobs(now=now.isoformat(), limit=MAX_TASKS):
            due = datetime.fromisoformat(job.next_run_at)
            late = (now - due).total_seconds() > LATE_SECONDS
            with self._lock:
                busy = job.job_id in self._running
                full = len(self._running) >= MAX_RUNNING
            if full and not busy and not late:
                continue  # sem vaga agora; tenta no próximo ciclo
            # Antes de executar: um reinício no meio não pode rodar a mesma hora duas vezes.
            self._advance(job, now)
            if late:
                self._record(job, due, "skipped", "Perdida: o Bauer estava desligado ou bloqueado nesse horário.")
            elif not self._begin(job, due=due, manual=False):
                self._record(job, due, "skipped", "Pulada: a execução anterior ainda estava em andamento.")

    # ── execução ─────────────────────────────────────────────────────────────
    def _begin(self, job: AutomationJob, *, due: datetime, manual: bool) -> bool:
        with self._lock:
            if job.job_id in self._running or len(self._running) >= MAX_RUNNING:
                return False
            run_id = f"autorun-{uuid.uuid4().hex[:12]}"
            self._running[job.job_id] = run_id
        try:
            self._store.create_run(job_id=job.job_id, due_at=due.isoformat(), status="running", run_id=run_id,
                                   metadata={"manual": manual, "session_id": f"schedule-{uuid.uuid4().hex}"})
            threading.Thread(target=self._work, args=(job, run_id), name=f"scheduled-{job.job_id}", daemon=True).start()
        except Exception:
            with self._lock:
                self._running.pop(job.job_id, None)
            raise
        return True

    def _work(self, job: AutomationJob, run_id: str) -> None:
        from .mcp_server import McpToolFailure

        status, error, answer = "failed", "", ""

        def started(turn_id: str) -> None:
            self._store.update_run(run_id, task_id=turn_id)

        token = IN_SCHEDULED_RUN.set(True)
        try:
            run = self._store.get_run(run_id)
            project = str(job.metadata.get("project_id") or "")
            if project and project not in {str(p.get("id")) for p in self._backend.projects()}:
                raise McpToolFailure("O projeto desta tarefa não está mais registrado.")
            answer = self._backend.run_turn(
                f"{job.prompt}\n\n(Chegou a hora deste pedido: faça-o agora e responda com o resultado.)",
                str(run.metadata["session_id"]) if run else f"schedule-{run_id}", project or NO_PROJECT,
                started,
            )
            status = "completed"
        except McpToolFailure as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 - vira desfecho da tarefa; o detalhe fica no log
            logger.warning("scheduled task failed: %s", type(exc).__name__)
            detail = getattr(exc, "detail", None)
            error = detail if isinstance(detail, str) else "A execução falhou. Veja os detalhes em Runs."
        finally:
            IN_SCHEDULED_RUN.reset(token)
            try:
                self._finish(job, run_id, status, error, answer)
            finally:
                with self._lock:
                    self._running.pop(job.job_id, None)

    def _finish(self, job: AutomationJob, run_id: str, status: str, error: str, answer: str) -> None:
        self._store.update_run(run_id, status=status, error=error, metadata={"answer": answer[:1000]})
        current = self._store.get_job(job.job_id)
        if current is None:
            self._store.delete_runs(job.job_id)  # excluída enquanto rodava
            return
        failures = 0 if status == "completed" else int(current.metadata.get("failures") or 0) + 1
        paused = failures >= MAX_FAILURES and current.status == "active"
        self._store.update_job(
            job.job_id, last_run_at=self._clock().isoformat(), run_count_delta=1,
            fail_count_delta=int(status != "completed"), status="paused" if paused else None,
            metadata={"failures": failures, **({"paused_reason": f"Pausada após {MAX_FAILURES} falhas seguidas."} if paused else {})})
        self._store.prune_runs(job.job_id, keep=KEEP_RUNS)

    def _record(self, job: AutomationJob, due: datetime, status: str, reason: str) -> None:
        run = self._store.create_run(job_id=job.job_id, due_at=due.isoformat(), status="running")
        self._store.update_run(run.run_id, status=status, error=reason)
        self._store.prune_runs(job.job_id, keep=KEEP_RUNS)

    def _advance(self, job: AutomationJob, now: datetime) -> None:
        once = job.schedule.get("type") == "once"
        self._store.update_job(job.job_id, next_run_at="" if once else next_run_after(job.schedule, after=now),
                               status="completed" if once else None)

    # ── leitura ──────────────────────────────────────────────────────────────
    def _job(self, task: str) -> AutomationJob:
        job = self._store.get_job(task) or self._store.get_job(_store_name(task))
        if job is None:
            raise ScheduledTaskError("Tarefa agendada não encontrada.")
        return job

    def _update(self, task: str, **changes: Any) -> AutomationJob:
        job = self._store.update_job(self._job(task).job_id, **changes)
        if job is None:
            raise ScheduledTaskError("Tarefa agendada não encontrada.")
        return job

    def _project_id(self, wanted: str) -> str:
        name = wanted.strip().casefold()
        if not name:
            return ""
        found = [p for p in self._backend.projects() if name in (str(p.get("name", "")).casefold(), str(p.get("id", "")))]
        if len(found) != 1:
            raise ScheduledTaskError("Projeto não encontrado, ou há mais de um com esse nome.")
        return str(found[0]["id"])

    def _describe(self, job: AutomationJob, *, names: dict[str, str] | None = None, runs: int = 5) -> dict[str, Any]:
        project = str(job.metadata.get("project_id") or "")
        if names is None:
            names = {str(p.get("id")): str(p.get("name") or "") for p in self._backend.projects()}
        return {
            "id": job.job_id, "name": str(job.metadata.get("title") or job.name), "prompt": job.prompt,
            "schedule": job.schedule_str, "timezone": str(job.schedule.get("timezone") or ""),
            "status": job.status, "paused_reason": str(job.metadata.get("paused_reason") or "") if job.status == "paused" else "",
            "next_run_at": job.next_run_at if job.status == "active" else "", "last_run_at": job.last_run_at,
            "run_count": job.run_count, "fail_count": job.fail_count,
            "project": {"id": project, "name": names.get(project, "projeto removido")} if project else None,
            "runs": [self._describe_run(run) for run in self._store.list_runs(job_id=job.job_id, limit=runs)],
        }

    def _describe_run(self, run: Any) -> dict[str, Any]:
        status = run.status
        if status == "running" and run.task_id and self._backend.run_status(run.task_id) == "waiting_approval":
            status = "waiting_approval"
        return {
            "id": run.run_id, "run_id": run.task_id, "status": status, "due_at": run.due_at,
            "started_at": run.queued_at, "finished_at": run.finished_at, "error": run.error,
            "answer": str(run.metadata.get("answer") or ""), "manual": bool(run.metadata.get("manual")),
        }


def _store_name(name: str) -> str:
    return "-".join(name.split())[:120]


def _key(name: str) -> str:
    return _store_name(name).casefold()
