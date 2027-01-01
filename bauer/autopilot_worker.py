"""O lado de dentro do container do autopilot (plano 070, fase 1).

Três comandos, todos no volume da execução: ``copiar`` recebe o projeto pela entrada
padrão, ``executar`` trabalha na meta e ``exportar`` devolve os arquivos. Nada do
que sai daqui é confiável: quem está fora confere tudo de novo.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from typing import Any

PROJECT = Path("/workspace/projeto")
RESULT_MARK = "RESULTADO"
#: Linha com o quadro atual, para quem acompanha de fora.
BOARD_MARK = "QUADRO"
BOARD_SECONDS = 2.0
CHECK_SECONDS = 300


def copy_in(stream: Any, project: Path = PROJECT) -> int:
    project.mkdir(parents=True, exist_ok=True)
    count = 0
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            archive.extract(member, project, filter="data")
            count += 1
    return count


def copy_out(stream: Any, project: Path = PROJECT) -> None:
    from .autopilot_run import project_files

    with tarfile.open(fileobj=stream, mode="w|") as archive:
        for name, path in project_files(project):
            archive.add(path, arcname=name, recursive=False)


def write_config(target: Path, order: dict[str, Any], *, gate_url: str, token: str) -> None:
    """Config desta execução. O saldo em dólar fica com o porteiro, que sabe o preço real."""
    import yaml

    target.write_text(yaml.safe_dump({
        "model": {"provider": "custom", "name": order["model"], "requested_context": 128_000},
        "openai": {"host": gate_url.removesuffix("/v1"), "api_key": token, "timeout_seconds": 180},
        # Sem ninguém para aprovar; quem contém o estrago é o container.
        "tools": {"shell_enabled": True},
        "autopilot": {
            "enabled": True, "mission": order["goal"], "poll_interval_s": 1, "approval_mode": "yolo",
            "max_minutes": order["minutes"], "max_tool_calls": order["tool_calls"], "max_cost_usd": 0,
        },
    }), encoding="utf-8")


def work(project: Path, config: Path, minutes: int) -> dict[str, Any]:
    """Controlador e despachante atuais, em sequência, até a meta terminar ou travar."""
    from .autonomous_budget import AutonomousBudget
    from .autopilot import AutopilotController, AutopilotState
    from .autopilot_planner import AutopilotPlanner
    from .config_loader import load_config
    from .task_dispatcher import TaskDispatcher

    settings = load_config(config)
    # Para o controlador, custo 0 é "esgotado"; aqui quer dizer que quem conta é o porteiro.
    budget = AutonomousBudget(max_cost_usd=math.inf, max_wall_seconds=minutes * 60,
                              max_tool_calls=settings.autopilot.max_tool_calls)
    controller = AutopilotController(project, config=settings, plan_fn=AutopilotPlanner().decompose, budget=budget)
    dispatcher = TaskDispatcher(project)
    models = config.with_name("models.yaml")
    models.write_text("models: {}\n", encoding="utf-8")
    announce_board(project)
    deadline = time.monotonic() + minutes * 60
    outcome, reason = "failed", "tempo esgotado"
    while time.monotonic() < deadline:
        tick = controller.tick()
        if tick.reason in {"goal_completed", "mission_completed"}:
            outcome, reason = "completed", ""
            break
        if tick.state in {AutopilotState.BLOCKED, AutopilotState.ERROR, AutopilotState.STOPPED}:
            reason = tick.reason
            break
        dispatcher.dispatch_once(config=config, models=models)
    tasks = [
        {"title": str(task.title)[:200], "status": str(task.status),
         "summary": str(getattr(task, "result", "") or task.metadata.get("result") or "")[-1500:],
         "error": plain_error(str(task.metadata.get("last_error") or ""))}
        for task in controller.task_manager.list_tasks()
    ]
    return {"outcome": outcome, "reason": reason, "tasks": tasks}


def announce_board(project: Path) -> None:
    """Conta ao operador em que tarefa o trabalho está; é só informação, nunca derruba a execução."""
    def watch() -> None:
        from .workspace_manager_factory import get_workspace_manager

        shown = ""
        while True:
            time.sleep(BOARD_SECONDS)
            try:
                tasks = [{"title": str(task.title)[:200], "status": str(task.status)}
                         for task in get_workspace_manager(project).list_tasks()][:50]
            except Exception:  # noqa: BLE001 - o quadro pode estar sendo escrito agora
                continue
            line = json.dumps(tasks)
            if tasks and line != shown:
                shown = line
                print("\n" + BOARD_MARK + line, flush=True)

    threading.Thread(target=watch, name="autopilot-board", daemon=True).start()


_REPEATED = "o agente ficou repetindo as mesmas ações e foi interrompido"
_LOOP_ENDINGS = (
    ("loop de tool calls repetidas", _REPEATED),
    ("repetiram outras já feitas", _REPEATED),
    ("loop detectado", _REPEATED),
    ("[system halt]", "as ferramentas falharam vezes demais seguidas"),
    ("guardrail de falhas acumuladas", "as ferramentas falharam vezes demais seguidas"),
    ("objetivo_pendente", "o agente parou sem cumprir a meta"),
    ("encerrou sem cumprir o objetivo", "o agente parou sem cumprir a meta"),
    ("orçamento esgotado", "o limite de ações ou de tempo acabou antes do fim"),
)


def plain_error(text: str) -> str:
    """O erro sem a moldura do terminal, que não diz nada a quem lê no painel."""
    flat = re.sub(r"[\s│]+", " ", text).lower()
    for mark, meaning in _LOOP_ENDINGS:
        if mark in flat:
            return meaning
    return text[-500:]


def run_check(command: str, project: Path) -> dict[str, Any] | None:
    if not command.strip():
        return None
    try:
        done = subprocess.run(shlex.split(command), cwd=project, capture_output=True, text=True, errors="replace",
                              timeout=CHECK_SECONDS, stdin=subprocess.DEVNULL, check=False)
        return {"command": command, "ok": done.returncode == 0, "output": (done.stdout + done.stderr)[-3000:]}
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {"command": command, "ok": False, "output": f"não rodou: {type(exc).__name__}"}


def end_with_operator() -> None:
    """Encerra este container se quem comanda sumir: a entrada padrão só fecha nesse caso.

    Lê direto do sistema: uma leitura pendente em ``sys.stdin`` quebraria a saída normal.
    """
    def watch() -> None:
        try:
            while os.read(0, 4096):
                pass
        except OSError:
            pass
        os._exit(75)

    threading.Thread(target=watch, name="autopilot-operator", daemon=True).start()


def main(argv: list[str]) -> int:
    if argv == ["copiar"]:
        print(copy_in(sys.stdin.buffer))
        return 0
    if argv == ["exportar"]:
        copy_out(sys.stdout.buffer)
        return 0
    if argv != ["executar"]:
        return 2
    order = json.loads(sys.stdin.readline())
    end_with_operator()
    config = Path("/tmp/autopilot/config.yaml")
    config.parent.mkdir(parents=True, exist_ok=True)
    write_config(config, order, gate_url=os.environ["BAUER_GATE_URL"], token=os.environ["BAUER_GATE_TOKEN"])
    os.environ["BAUER_TASK_BACKEND"] = "sqlite"
    # O quadro interno reescreve o TASKS.md; o do projeto volta como estava.
    board = PROJECT / "TASKS.md"
    original = board.read_bytes() if board.is_file() else None
    try:
        result = work(PROJECT, config, int(order["minutes"]))
    finally:
        if original is None:
            board.unlink(missing_ok=True)
        else:
            board.write_bytes(original)
    result["check"] = run_check(str(order.get("check") or ""), PROJECT)
    print("\n" + RESULT_MARK + json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
