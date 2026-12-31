"""``bauer autopilot``: uma meta em um projeto, em container isolado, com revisão depois."""

from __future__ import annotations

import os
import socket
import subprocess
from pathlib import Path

import typer

from ._common import console

autopilot_app = typer.Typer(help="Autopilot isolado por projeto (não altera a pasta original).", no_args_is_help=True)
_ROOT = Path("memory/runtime")


def _image(explicit: str) -> str:
    found = explicit or os.environ.get("BAUER_AUTOPILOT_IMAGE", "")
    if not found and Path("/.dockerenv").exists():
        done = subprocess.run(["docker", "inspect", socket.gethostname(), "--format", "{{.Config.Image}}"],
                              capture_output=True, text=True, timeout=20, check=False)
        found = done.stdout.strip() if done.returncode == 0 else ""
    return found


@autopilot_app.command("run")
def autopilot_run_cmd(
    goal: str = typer.Argument(..., help="A meta, em uma frase"),
    project: Path = typer.Option(..., "--project", help="Pasta do projeto; só é lida"),
    model: str = typer.Option(..., "--model", help="chatgpt:MODELO ou openrouter:MODELO"),
    reserve: str = typer.Option("", "--reserve", help="Usado se o principal falhar; o OpenRouter cobra por uso"),
    minutes: int = typer.Option(15, "--minutes"),
    max_cost: float = typer.Option(0.5, "--max-cost", help="US$, vale para o OpenRouter"),
    max_requests: int = typer.Option(60, "--max-requests"),
    max_tokens: int = typer.Option(1_000_000, "--max-tokens"),
    disk: float = typer.Option(5.0, "--disk", help="GB que a cópia e o trabalho podem ocupar"),
    check: str = typer.Option("", "--check", help="Comando de conferência ao final, ex.: 'pytest -q'"),
    image: str = typer.Option("", "--image", help="Imagem do Bauer; padrão: a deste container"),
    config: Path = typer.Option(Path("config.yaml"), "--config"),
    root: Path = typer.Option(_ROOT, "--runtime-root"),
):
    """Roda a meta em uma cópia e mostra o que mudou."""
    from ..autopilot_run import AutopilotRunError, ProjectRun, RunOrder, model_accounts
    from ..config_loader import load_config
    from ..core.runtime.resilience import RuntimeControl

    try:
        chosen = _image(image)
        if not chosen:
            raise AutopilotRunError("informe a imagem do Bauer com --image")
        accounts = model_accounts(load_config(config), [m for m in (model, reserve) if m], minutes=minutes)
        order = RunOrder(project.resolve(), goal, accounts, minutes=minutes, max_cost_usd=max_cost,
                         max_requests=max_requests, max_tokens=max_tokens, check=check, disk_gb=disk)
        control = RuntimeControl(root=root)
        if control.kill_switch_enabled():
            raise AutopilotRunError("o bloqueio geral do Bauer está ligado")
        record = ProjectRun(order, image=chosen, root=root, should_stop=control.kill_switch_enabled).run()
    except AutopilotRunError as exc:
        console.print(f"[red]Não rodou:[/red] {exc}")
        raise typer.Exit(1) from exc
    _show(record)
    raise typer.Exit(0 if record["status"] == "completed" else 1)


@autopilot_app.command("stop")
def autopilot_stop_cmd(
    run_id: str = typer.Argument("", help="Execução; vazio para todas"),
    root: Path = typer.Option(_ROOT, "--runtime-root"),
):
    """Encerra o container e guarda o trabalho parcial para revisão."""
    from ..autopilot_run import recover_runs, request_stop

    asked = request_stop(root, run_id)
    abandoned = [record["id"] for record in recover_runs(root)]
    for name in asked:
        console.print(f"{name}: {'encerrada; estava sem dono' if name in abandoned else 'parada pedida'}", markup=False)
    if not asked:
        console.print("Nenhuma execução em andamento.")


@autopilot_app.command("list")
def autopilot_list_cmd(root: Path = typer.Option(_ROOT, "--runtime-root")):
    """Execuções guardadas, da mais nova para a mais antiga."""
    from ..autopilot_run import list_runs

    for record in list_runs(root):
        total = sum(len(names) for names in record["changes"].values())
        console.print(f"{record['id']}  {record['status']}  {Path(record['project']).name}  {total} mudança(s)  {record['goal'][:60]}",
                      markup=False)


@autopilot_app.command("show")
def autopilot_show_cmd(run_id: str, root: Path = typer.Option(_ROOT, "--runtime-root")):
    """Detalhe de uma execução."""
    from ..autopilot_run import list_runs

    record = next((item for item in list_runs(root) if item["id"] == run_id), None)
    if record is None:
        console.print("[red]Execução não encontrada.[/red]")
        raise typer.Exit(1)
    _show(record)


def _show(record: dict) -> None:
    usage = record["usage"]
    lines = [f"{record['id']}: {record['status']}" + (f" ({record['reason']})" if record["reason"] else ""),
             f"gasto: {usage['requests']} pedidos, {usage['tokens']} tokens, US$ {usage['cost_usd']:.4f}"
             + (" (parte desconhecida)" if usage.get("unknown") else "")]
    for kind, label in (("added", "novo"), ("modified", "alterado"), ("deleted", "apagado")):
        lines += [f"  {label}: {name}" for name in record["changes"][kind]]
    lines += [f"  tarefa {str(task.get('status', '')).lower()}: {' '.join(str(task.get('error') or '').split())[-200:]}"
              for task in record.get("tasks") or [] if task.get("error")]
    if record.get("check"):
        lines.append(f"conferência '{record['check']['command']}': {'passou' if record['check']['ok'] else 'falhou'}")
    if record.get("partial"):
        lines.append("O trabalho parcial foi guardado para revisão.")
    lines.append("A pasta original não foi alterada.")
    console.print("\n".join(lines), markup=False)
