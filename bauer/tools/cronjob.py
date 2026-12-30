"""Cronjob tools: agenda e roda jobs recorrentes (.bauer_cron.json).

Mixin herdado por ToolRouter. _cronjob (action=run) executa o comando pelo
dispatcher governado (``execute_governed`` → run_command/execute_code), com
os mesmos gates de uma chamada direta (sprint 61, T01).
"""

from __future__ import annotations

from pathlib import Path

from .base import ToolError, execute_governed, load_internal_json, save_internal_json


class CronjobToolsMixin:
    """Agendamento simples de jobs recorrentes no workspace."""

    _CRONJOB_FILE = ".bauer_cronjobs.json"

    def _cronjob_path(self) -> Path:
        return self.workspace / self._CRONJOB_FILE

    def _cronjob_load(self) -> dict:
        return load_internal_json(self._cronjob_path(), self.workspace, "Os cronjobs")

    def _cronjob_save(self, data: dict) -> None:
        save_internal_json(self._cronjob_path(), self.workspace, data, "Os cronjobs")

    def _cronjob_next_run(self, schedule: dict) -> str:
        """Calcula próxima execução como string legível."""
        from datetime import datetime, timezone as _tz, timedelta
        now = datetime.now(_tz.utc)

        if schedule["type"] == "interval":
            unit = schedule["unit"]
            val = schedule["value"]
            delta = timedelta(**{unit: val})
            nxt = now + delta
            return nxt.isoformat()

        if schedule["type"] == "daily":
            nxt = now.replace(
                hour=schedule["hour"], minute=schedule["minute"],
                second=0, microsecond=0,
            )
            if nxt <= now:
                nxt += timedelta(days=1)
            return nxt.isoformat()

        return "cron — calculado em runtime"

    def _cronjob(self, args: dict) -> str:
        """Gerencia tarefas agendadas persistentes."""
        from datetime import datetime, timezone as _tz

        action = str(args.get("action", "")).lower().strip()
        if not action:
            raise ToolError("cronjob requer 'action': create | list | delete | run | pause | resume.")

        from ..scheduled_tasks import IN_SCHEDULED_RUN

        if IN_SCHEDULED_RUN.get():
            raise ToolError("cronjob: esta já é a execução agendada. Faça o pedido e responda com o resultado.")
        service = getattr(self, "_scheduled_tasks", None)
        name = str(args.get("name", "")).strip()
        if service is not None:
            scheduled = self._scheduled_task(service, action, name, args)
            if scheduled is not None:
                return scheduled
        elif str(args.get("prompt") or "").strip():
            raise ToolError("cronjob com 'prompt' só funciona no painel (bauer serve), que executa na hora marcada.")

        jobs = self._cronjob_load()

        # ── create ──────────────────────────────────────────────────────────
        if action == "create":
            name = str(args.get("name", "")).strip()
            command = str(args.get("command", "")).strip()
            schedule_str = str(args.get("schedule", "")).strip()
            mode = str(args.get("mode", "python")).lower().strip()

            if not name:
                raise ToolError("cronjob create requer 'name'.")
            if not command:
                raise ToolError("cronjob create requer 'command'.")
            if not schedule_str:
                raise ToolError("cronjob create requer 'schedule'.")
            if mode not in ("python", "shell"):
                raise ToolError("cronjob: 'mode' deve ser 'python' ou 'shell'.")
            if mode == "shell" and "run_command" not in getattr(self, "_tools", {}):
                raise ToolError(
                    "cronjob: modo 'shell' exige shell habilitado (tools.shell_enabled); "
                    "use mode='python' ou habilite o shell."
                )
            if name in jobs:
                raise ToolError(
                    f"Job '{name}' ja existe. Use delete primeiro ou escolha outro nome."
                )

            schedule = self._parse_schedule(schedule_str)
            next_run = self._cronjob_next_run(schedule)
            now = datetime.now(_tz.utc).isoformat()

            jobs[name] = {
                "command": command,
                "mode": mode,
                "schedule": schedule,
                "schedule_str": schedule_str,
                "status": "active",
                "created_at": now,
                "last_run": None,
                "last_result": None,
                "next_run": next_run,
                "run_count": 0,
            }
            self._cronjob_save(jobs)
            return (
                f"Job '{name}' criado.\n"
                f"  Modo:      {mode}\n"
                f"  Schedule:  {schedule_str}\n"
                f"  Prox. run: {next_run}\n"
                f"  Comando:   {command[:80]}{'...' if len(command) > 80 else ''}\n"
                "Atenção: job de comando NÃO dispara sozinho; use action=run. "
                "Para executar no horário, crie com 'prompt' no painel."
            )

        # ── list ────────────────────────────────────────────────────────────
        elif action == "list":
            if not jobs:
                return "Nenhum cronjob configurado."
            lines = [f"Cronjobs ({len(jobs)}):"]
            for jname, jdata in sorted(jobs.items()):
                status_icon = "▶" if jdata["status"] == "active" else "⏸"
                last = jdata.get("last_run") or "nunca"
                lines.append(
                    f"  {status_icon} {jname} [{jdata['mode']}] "
                    f"— {jdata['schedule_str']} "
                    f"| runs: {jdata['run_count']} | ultimo: {last[:19] if last != 'nunca' else 'nunca'}"
                )
            return "\n".join(lines)

        # ── delete ──────────────────────────────────────────────────────────
        elif action == "delete":
            name = str(args.get("name", "")).strip()
            if not name:
                raise ToolError("cronjob delete requer 'name'.")
            if name not in jobs:
                raise ToolError(f"Job '{name}' nao encontrado.")
            del jobs[name]
            self._cronjob_save(jobs)
            return f"Job '{name}' removido."

        # ── run ─────────────────────────────────────────────────────────────
        elif action == "run":
            name = str(args.get("name", "")).strip()
            if not name:
                raise ToolError("cronjob run requer 'name'.")
            if name not in jobs:
                raise ToolError(f"Job '{name}' nao encontrado.")

            job = jobs[name]
            now = datetime.now(_tz.utc).isoformat()

            result = self._cronjob_run_governed(job, args)

            # Recarrega: a chamada governada pode ter demorado (aprovação).
            jobs = self._cronjob_load()
            if name not in jobs:
                return f"[{name}] Executado em {now[:19]}Z (job removido durante a execução)\n{result}"
            jobs[name]["last_run"] = now
            jobs[name]["last_result"] = result[:500]
            jobs[name]["run_count"] = jobs[name].get("run_count", 0) + 1
            jobs[name]["next_run"] = self._cronjob_next_run(job["schedule"])
            self._cronjob_save(jobs)
            return f"[{name}] Executado em {now[:19]}Z\n{result}"

        # ── pause / resume ──────────────────────────────────────────────────
        elif action in ("pause", "resume"):
            name = str(args.get("name", "")).strip()
            if not name:
                raise ToolError(f"cronjob {action} requer 'name'.")
            if name not in jobs:
                raise ToolError(f"Job '{name}' nao encontrado.")
            new_status = "paused" if action == "pause" else "active"
            jobs[name]["status"] = new_status
            self._cronjob_save(jobs)
            icon = "⏸" if new_status == "paused" else "▶"
            return f"{icon} Job '{name}' {new_status}."

        else:
            raise ToolError(
                f"Acao '{action}' desconhecida. Use: create | list | delete | run | pause | resume."
            )

    def _scheduled_task(self, service, action: str, name: str, args: dict) -> str | None:
        """Tarefa em texto, executada pelo painel. ``None``: o pedido é sobre um job de comando."""
        from ..projects_registry import find_project_for_cwd
        from ..scheduled_tasks import ScheduledTaskError

        prompt = str(args.get("prompt") or "").strip()
        try:
            if action == "create" and prompt:
                project = str(args.get("project") or "").strip()
                if project.casefold() in {"none", "nenhum", "sem projeto"}:
                    project = ""
                elif not project:
                    project = find_project_for_cwd(self.workspace) or ""
                task = service.create(name=name, prompt=prompt, schedule=str(args.get("schedule") or ""), project=project)
                where = task["project"]["name"] if task["project"] else "sem projeto"
                return (f"Tarefa agendada '{task['name']}' criada ({where}).\n  Quando: {task['schedule']} "
                        f"({task['timezone'] or 'UTC'})\n  Próxima execução: {task['next_run_at']}\n"
                        "Acompanhe em Autonomia contínua > Tarefas agendadas.")
            tasks = service.list(runs=1)["tasks"]
            if action == "list":
                lines = [f"Tarefas agendadas ({len(tasks)}):"]
                lines += [f"  {t['name']} [{t['status']}] {t['schedule']} | próxima: {t['next_run_at'] or '-'} | "
                          f"última: {t['runs'][0]['status'] if t['runs'] else 'nunca rodou'}" for t in tasks]
                commands = self._cronjob_load()
                if commands:
                    lines.append(f"Jobs de comando, só manuais: {', '.join(sorted(commands))}")
                return "\n".join(lines)
            task = next((t for t in tasks if name and name.casefold() in (t["name"].casefold(), t["id"])), None)
            if task is None or action not in {"delete", "run", "pause", "resume"}:
                return None
            if action == "delete":
                service.delete(task["id"])
                return f"Tarefa agendada '{task['name']}' excluída."
            {"run": service.run_now, "pause": service.pause, "resume": service.resume}[action](task["id"])
            return f"Tarefa agendada '{task['name']}': {'execução iniciada' if action == 'run' else 'atualizada'}."
        except ScheduledTaskError as exc:
            raise ToolError(f"cronjob: {exc}") from exc

    def _cronjob_run_governed(self, job: dict, args: dict) -> str:
        """Roda o comando persistido pelo MESMO caminho de run_command/execute_code (T01).

        ``ToolRouter.execute`` aplica contexto/allowlist da tool, HARDLINE,
        policy ``shell.execute`` (ask/deny/aprovação), command guards, dry-run,
        aprovação por LLM, ShellRunner (allowlist + denylist + safe_mode),
        timeout e auditoria. O budget não conta a chamada interna de novo.
        ``approval_id`` do cronjob é repassado para retomar a chamada aprovada.
        """
        command = str(job.get("command", ""))
        if job.get("mode") == "python":
            inner, inner_args = "execute_code", {"code": command, "timeout": 60}
        elif job.get("mode") == "shell":
            from ..shell_runner import _DENYLIST as _SR_DENYLIST

            for pattern in _SR_DENYLIST:
                if pattern.search(command):
                    raise ToolError(
                        f"cronjob run: comando bloqueado por denylist — padrão '{pattern.pattern}'. "
                        f"Edite o job para remover o comando perigoso."
                    )
            if "run_command" not in getattr(self, "_tools", {}):
                raise ToolError(
                    "cronjob run: modo 'shell' exige shell habilitado (tools.shell_enabled); "
                    "o job não foi executado."
                )
            inner, inner_args = "run_command", {"command": command}
        else:
            raise ToolError(f"cronjob run: modo inválido {job.get('mode')!r}.")
        if args.get("approval_id"):
            inner_args["approval_id"] = args["approval_id"]
        return execute_governed(self, inner, inner_args)

    def _parse_schedule(self, schedule: str) -> dict:
        """Parseia schedule string para dict normalizado.

        Formatos suportados:
          every 30m / every 2h / every 1d
          daily 09:00
          cron: */5 * * * *
        """
        s = schedule.strip().lower()

        if s.startswith("every "):
            rest = s[6:].strip()
            unit_map = {"m": "minutes", "h": "hours", "d": "days",
                        "min": "minutes", "hour": "hours", "day": "days",
                        "mins": "minutes", "hours": "hours", "days": "days"}
            for suffix, unit in sorted(unit_map.items(), key=lambda x: -len(x[0])):
                if rest.endswith(suffix):
                    try:
                        n = int(rest[: -len(suffix)].strip())
                        return {"type": "interval", "unit": unit, "value": n}
                    except ValueError:
                        pass
            raise ToolError(
                f"Schedule '{schedule}' invalido. Exemplos: 'every 30m', 'every 2h', 'every 1d'."
            )

        if s.startswith("daily "):
            time_str = schedule.strip()[6:].strip()
            try:
                h, m_str = time_str.split(":")
                return {"type": "daily", "hour": int(h), "minute": int(m_str)}
            except Exception:
                raise ToolError(
                    f"Schedule '{schedule}' invalido. Formato: 'daily HH:MM' (ex: 'daily 09:00')."
                )

        if s.startswith("cron:") or s.startswith("cron "):
            expr = schedule.strip()[5:].strip()
            parts = expr.split()
            if len(parts) != 5:
                raise ToolError(
                    f"Expressao cron invalida: '{expr}'. Formato: '*/5 * * * *' (5 campos)."
                )
            return {"type": "cron", "expression": expr}

        raise ToolError(
            f"Schedule '{schedule}' nao reconhecido.\n"
            "Formatos suportados:\n"
            "  every 30m | every 2h | every 1d\n"
            "  daily 09:00\n"
            "  cron: */5 * * * *"
        )
