"""Opera runs governados: executar, aprovar, negar, retomar, cancelar e recuperar.

O nome ``bauer kernel`` é o antigo; a governança é a de ``bauer.agno_runtime``.
"""

from __future__ import annotations

from pathlib import Path

import typer

from ._common import console

kernel_app = typer.Typer(help="Executa e opera runs governados.")


def _build(config: Path, state_dir: Path, *, with_policy: bool):
    from ..config_loader import load_config
    from ..agno_runtime import build_governance

    cfg = None
    try:
        cfg = load_config(config)
    except Exception:  # noqa: BLE001 — kernel funciona sem config (defaults)
        cfg = None
    workspace = "workspace"
    try:
        if cfg is not None and getattr(cfg.agent, "workspace", ""):
            workspace = str(cfg.agent.workspace)
    except Exception as exc:  # noqa: BLE001 — workspace default é aceitável
        from ..logging_config import log_suppressed
        log_suppressed("kernel_cmd.workspace", exc)
    return build_governance(cfg, root=str(state_dir), workspace=workspace,
                        with_policy=with_policy), cfg


def _executor(cfg, state_dir: Path, model: str = ""):
    """Um turno pelo Agno, com o provider e o modelo da config."""
    from ..core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter

    def executa(payload: dict) -> dict:
        spec = {"provider": str(cfg.model.provider), "model": model or str(cfg.model.name),
                **(payload.get("agent_spec") or {})}
        return AgnoRuntimeAdapter(config=cfg, runtime_policy_root=state_dir).run_agent({**payload, "agent_spec": spec})

    return executa


@kernel_app.command("run")
def kernel_run_cmd(
    task: str = typer.Argument(..., help="Tarefa a executar"),
    agent_id: str = typer.Option("default", "--agent"),
    model: str = typer.Option("", "--model", help="Modelo (vazio = model.name do config)"),
    config: Path = typer.Option(Path("config.yaml"), "--config"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
    no_policy: bool = typer.Option(False, "--no-policy", help="Pula a policy (debug)"),
):
    """Executa uma tarefa pelo Agno, com policy, orçamento e gates."""
    from ..agno_runtime import RunRequest

    kernel, cfg = _build(config, state_dir, with_policy=not no_policy)
    if cfg is None:
        console.print(f"[red]Nao consegui ler a config:[/red] {config}")
        raise typer.Exit(code=1)
    ksec = getattr(cfg, "kernel", None)
    out = kernel.execute(RunRequest(
        task=task, agent_id=agent_id, runtime_adapter="agno",
        max_retries=int(getattr(ksec, "max_retries", 0) or 0),
        retry_backoff_s=float(getattr(ksec, "retry_backoff_s", 0.0) or 0.0),
    ), executor=_executor(cfg, state_dir, model))

    color = {"completed": "green", "waiting_approval": "yellow"}.get(out.status, "red")
    console.print(f"[{color}]{out.status}[/{color}] run={out.run_id}")
    if out.policy_action:
        console.print(f"[dim]policy: {out.policy_action} — {out.policy_reason}[/dim]")
    if out.error:
        console.print(f"[red]{out.error}[/red]")
    if out.output:
        console.print(str(out.output))
    if out.status not in {"completed", "waiting_approval"}:
        raise typer.Exit(code=1)


@kernel_app.command("resume")
def kernel_resume_cmd(
    run_id: str = typer.Argument(...),
    config: Path = typer.Option(Path("config.yaml"), "--config"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Retoma um run pausado/aguardando aprovação (→ queued)."""
    kernel, _ = _build(config, state_dir, with_policy=False)
    try:
        kernel.resume(run_id)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    console.print(f"[green]queued[/green] {run_id}")


@kernel_app.command("cancel")
def kernel_cancel_cmd(
    run_id: str = typer.Argument(...),
    config: Path = typer.Option(Path("config.yaml"), "--config"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Cancela um run (idempotente em estados terminais)."""
    kernel, _ = _build(config, state_dir, with_policy=False)
    try:
        result = kernel.cancel(run_id)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    console.print(f"[red]{result['status']}[/red] {run_id}")


@kernel_app.command("recover")
def kernel_recover_cmd(
    max_age_s: int = typer.Option(900, "--max-age-s", help="Idade minima (s) p/ considerar preso"),
    config: Path = typer.Option(Path("config.yaml"), "--config"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Recupera runs presos em estados nao-terminais (pos-restart/crash)."""
    kernel, _ = _build(config, state_dir, with_policy=False)
    recovered = kernel.recover(max_age_s=max_age_s)
    if not recovered:
        console.print("[green]Nenhum run preso.[/green]")
        return
    for item in recovered:
        console.print(f"[yellow]recuperado[/yellow] {item['run_id']} → {item['status']}")


@kernel_app.command("approve")
def kernel_approve_cmd(
    approval_id: str = typer.Argument(...),
    config: Path = typer.Option(Path("config.yaml"), "--config"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Aprova um run em waiting_approval e continua a execução."""
    kernel, cfg = _build(config, state_dir, with_policy=False)
    try:
        out = kernel.approve(approval_id, executor=_executor(cfg, state_dir) if cfg is not None else None)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    if isinstance(out, dict):
        console.print(f"[green]approved[/green] {approval_id} → run {out.get('run_id')} queued")
        return
    color = "green" if out.ok else "red"
    console.print(f"[{color}]{out.status}[/{color}] run={out.run_id}")
    if out.output:
        console.print(str(out.output))


@kernel_app.command("deny")
def kernel_deny_cmd(
    approval_id: str = typer.Argument(...),
    config: Path = typer.Option(Path("config.yaml"), "--config"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Nega uma aprovação pendente (run → failed)."""
    kernel, _ = _build(config, state_dir, with_policy=False)
    try:
        out = kernel.deny(approval_id)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    console.print(f"[red]denied[/red] {approval_id} (run {out.get('run_id')})")
