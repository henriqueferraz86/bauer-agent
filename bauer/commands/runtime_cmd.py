"""Comando bauer runtime (inclui subgrupo service)."""

from __future__ import annotations

from rich.panel import Panel
from pathlib import Path
from rich.table import Table
import sqlite3
import typer

from ._common import _PROJECT_WORKSPACE, console

runtime_app = typer.Typer(help="Supervisor always-on: dispatcher, cron, outbox e kanban")
runtime_agents_app = typer.Typer(help="Agents formais registrados no runtime")
runtime_teams_app = typer.Typer(help="Times formais e delegacao governada")
runtime_fleet_app = typer.Typer(help="Supervisor multi-projeto do Autopilot")

runtime_service_app = typer.Typer(
    help="Runtime como SERVICO do sistema (systemd/Task Scheduler) — sobe no boot, reinicia em crash"
)

runtime_app.add_typer(runtime_agents_app, name="agents")
runtime_app.add_typer(runtime_teams_app, name="teams")
runtime_app.add_typer(runtime_service_app, name="service")
runtime_app.add_typer(runtime_fleet_app, name="fleet")


def _fleet_paths(config: Path | None, models: Path | None) -> tuple[Path, Path]:
    """Resolve Fleet paths at call time, independent of the current directory."""
    from ..paths import config_path, models_path

    return (
        (config or config_path()).expanduser().resolve(),
        (models or models_path()).expanduser().resolve(),
    )


def _fleet_runtime(root: Path | None, config: Path | None, models: Path | None):
    from ..config_loader import load_config
    from ..fleet_supervisor import FleetSupervisor, fleet_root_from_config

    config, models = _fleet_paths(config, models)
    cfg = load_config(config)
    fleet_cfg = cfg.fleet
    workspace_root = fleet_root_from_config(fleet_cfg, root)
    return FleetSupervisor(
        workspace_root,
        config=config,
        models=models,
        fleet_config=fleet_cfg,
        autopilot_enabled=bool(cfg.autopilot.enabled),
    )


def _fleet_config_option() -> Path | None:
    """Typer helper kept separate to make the canonical default explicit."""
    return None


def _runtime_config_path(config: Path | None) -> Path:
    """Resolve runtime config defaults canonically, never from the CWD."""
    from ..config_loader import ConfigError
    from ..paths import config_path

    path = (config if config is not None else config_path()).expanduser().resolve()
    if config is not None and not path.exists():
        raise ConfigError(f"Arquivo de config explícito não encontrado: {path}")
    return path


def _fleet_print_summary(fleet, *, prefix: str = "Fleet") -> None:
    """Print a compact operational summary after ``up`` or ``status``."""
    result = fleet.status().to_dict()
    projects = result.get("projects", [])
    print_fn = console.print
    print_fn(
        f"[bold]{prefix}:[/bold] state={result['state']} "
        f"alive={result['fleet_alive']} projetos={len(projects)} "
        f"root={result['root']}"
    )
    blockers: list[str] = []
    for project in projects:
        autopilot = project.get("autopilot") or {}
        reason = str(autopilot.get("reason") or "").strip()
        if reason:
            blockers.append(f"{Path(project['path']).name}: {reason}")
    if not projects:
        print_fn(
            "[yellow]Nenhum projeto descoberto.[/yellow] "
            "Adicione um projeto com .git, pyproject.toml, package.json, "
            "Cargo.toml, go.mod ou TASKS.md sob a raiz."
        )
    elif blockers:
        print_fn("[yellow]Bloqueios:[/yellow] " + "; ".join(blockers))
        if any("mission_required" in item for item in blockers):
            print_fn(
                "[dim]Missão ausente: use `bauer runtime fleet up --mission \"...\"` "
                "ou configure autopilot.mission no config canônico.[/dim]"
            )

    try:
        from ..config_loader import load_config
        from ..provider_profile import get_profile

        cfg = load_config(fleet.config)
        profile = get_profile(cfg.model.provider)
        if profile is not None and not profile.is_configured():
            env_name = ", ".join(profile.env_vars) or "a credencial do provider"
            print_fn(
                f"[yellow]Credencial ausente:[/yellow] configure {env_name} "
                "no ambiente/.env antes de executar tarefas."
            )
        elif cfg.model.provider == "ollama":
            print_fn(
                f"[dim]Modelo local: confirme o Ollama ativo e, se necessário, "
                f"execute `ollama pull {cfg.model.name}`.[/dim]"
            )
    except Exception:
        print_fn("[dim]Diagnóstico de provider indisponível; consulte `bauer doctor`.[/dim]")


@runtime_fleet_app.command("up")
def runtime_fleet_up_cmd(
    root: Path | None = typer.Option(None, "--root", help="Raiz dos projetos; default: ~/.bauer/workspace"),
    config: Path | None = typer.Option(_fleet_config_option(), "--config", help="Config canônico: ~/.bauer/config.yaml"),
    models: Path | None = typer.Option(None, "--models", help="Registry canônico: ~/.bauer/models.yaml"),
    mission: str | None = typer.Option(None, "--mission", help="Missão global; sobrescreve autopilot.mission explicitamente"),
    background: bool = typer.Option(True, "--background/--foreground"),
):
    """Prepara defaults seguros, descobre projetos e inicia o Fleet idempotentemente."""
    from ..fleet_bootstrap import FleetBootstrapError, prepare_fleet_config

    config_path, models_path = _fleet_paths(config, models)
    try:
        prepared = prepare_fleet_config(config_path, root=root, mission=mission)
        fleet = _fleet_runtime(root, prepared.config_path, models_path)
        projects = fleet.projects()
        if background:
            result = fleet.start_background()
            console.print(
                f"[green]Fleet pronto[/green] pid={result.get('pid') or '-'} "
                f"projetos_descobertos={len(projects)} "
                f"config={prepared.config_path}"
            )
            console.print(f"[dim]Logs: {result.get('log_path', fleet.store.log_file)}[/dim]")
            _fleet_print_summary(fleet, prefix="Resumo")
            return
        console.print(f"[green]Fleet preparado[/green] config={prepared.config_path}")
        fleet.run_forever()
    except FleetBootstrapError as exc:
        console.print(f"[red]Bootstrap do Fleet falhou:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    except Exception as exc:
        console.print(f"[red]Fleet não iniciou:[/red] {exc}")
        raise typer.Exit(code=1) from exc


@runtime_fleet_app.command("discover")
def runtime_fleet_discover_cmd(
    root: Path | None = typer.Option(None, "--root", help="Raiz dos projetos; default: ~/.bauer/workspace"),
    config: Path | None = typer.Option(_fleet_config_option(), "--config", help="Config canônico: ~/.bauer/config.yaml"),
    models: Path | None = typer.Option(None, "--models", help="Registry canônico: ~/.bauer/models.yaml"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Lista os projetos elegíveis sem iniciar nenhum processo."""
    import json as _json

    fleet = _fleet_runtime(root, config, models)
    result = fleet.discover_status()
    if as_json:
        console.print(_json.dumps(result, ensure_ascii=False, indent=2), soft_wrap=True)
        return
    table = Table(title=f"Fleet projects — {result['root']}", show_lines=False)
    table.add_column("ID", style="cyan")
    table.add_column("Projeto")
    table.add_column("Marcador")
    for project in result["projects"]:
        table.add_row(project["id"], project["path"], project["marker"])
    console.print(table)
    console.print(f"[dim]{result['count']} projeto(s) elegível(is); nenhum processo iniciado.[/dim]")


@runtime_fleet_app.command("start")
def runtime_fleet_start_cmd(
    root: Path | None = typer.Option(None, "--root", help="Raiz dos projetos; default: ~/.bauer/workspace"),
    config: Path | None = typer.Option(_fleet_config_option(), "--config", help="Config canônico: ~/.bauer/config.yaml"),
    models: Path | None = typer.Option(None, "--models", help="Registry canônico: ~/.bauer/models.yaml"),
    background: bool = typer.Option(True, "--background/--foreground"),
    dry_run: bool = typer.Option(False, "--dry-run"),
):
    """Inicia um runtime Autopilot isolado para cada projeto descoberto."""
    import json as _json

    fleet = _fleet_runtime(root, config, models)
    projects = fleet.projects()
    if dry_run:
        result = fleet.discover_status()
        result["would_start"] = [str(project.path) for project in projects]
        console.print(_json.dumps(result, ensure_ascii=False, indent=2), soft_wrap=True)
        return
    if background:
        result = fleet.start_background()
        console.print(
            f"[green]Fleet supervisor iniciado[/green] pid={result.get('pid') or '-'} "
            f"projetos_detectados={len(projects)}"
        )
        console.print(f"[dim]Logs: {result.get('log_path', fleet.store.log_file)}[/dim]")
        return
    console.print("[green]Fleet supervisor iniciado em foreground[/green] Ctrl+C para parar.")
    fleet.run_forever()


@runtime_fleet_app.command("supervise", hidden=True)
def runtime_fleet_supervise_cmd(
    root: Path = typer.Option(..., "--root"),
    config: Path | None = typer.Option(_fleet_config_option(), "--config", help="Config canônico: ~/.bauer/config.yaml"),
    models: Path | None = typer.Option(None, "--models", help="Registry canônico: ~/.bauer/models.yaml"),
):
    """Processo interno que coordena os runtimes dos projetos."""
    fleet = _fleet_runtime(root, config, models)
    fleet.run_forever()


@runtime_fleet_app.command("status")
def runtime_fleet_status_cmd(
    root: Path | None = typer.Option(None, "--root", help="Raiz dos projetos; default: ~/.bauer/workspace"),
    config: Path | None = typer.Option(_fleet_config_option(), "--config", help="Config canônico: ~/.bauer/config.yaml"),
    models: Path | None = typer.Option(None, "--models", help="Registry canônico: ~/.bauer/models.yaml"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Mostra o estado do fleet e de cada projeto supervisionado."""
    import json as _json

    fleet = _fleet_runtime(root, config, models)
    result = fleet.status().to_dict()
    if as_json:
        console.print(_json.dumps(result, ensure_ascii=False, indent=2), soft_wrap=True)
        return
    console.print(
        f"[bold]Fleet:[/bold] state={result['state']} pid={result.get('fleet_pid') or '-'} "
        f"alive={result['fleet_alive']} paused={result['paused']} kill_switch={result['kill_switch']}"
    )
    table = Table(title=f"Fleet projects — {result['root']}", show_lines=False)
    table.add_column("Projeto", style="cyan")
    table.add_column("Fleet")
    table.add_column("Runtime")
    table.add_column("PID")
    table.add_column("Autopilot")
    table.add_column("Motivo")
    for project in result["projects"]:
        autopilot = project.get("autopilot") or {}
        table.add_row(
            Path(project["path"]).name,
            str(project.get("state", "-")),
            str(project.get("runtime_state", "-")),
            str(project.get("supervisor_pid") or "-"),
            str(autopilot.get("state", "-")),
            str(autopilot.get("reason", "-")),
        )
    console.print(table)
    _fleet_print_summary(fleet, prefix="Diagnóstico")


@runtime_fleet_app.command("stop")
def runtime_fleet_stop_cmd(
    root: Path | None = typer.Option(None, "--root", help="Raiz dos projetos; default: ~/.bauer/workspace"),
    config: Path | None = typer.Option(_fleet_config_option(), "--config", help="Config canônico: ~/.bauer/config.yaml"),
    models: Path | None = typer.Option(None, "--models", help="Registry canônico: ~/.bauer/models.yaml"),
    no_terminate: bool = typer.Option(False, "--no-terminate"),
):
    """Para o fleet e solicita parada de todos os runtimes filhos."""
    fleet = _fleet_runtime(root, config, models)
    result = fleet.request_stop(terminate=not no_terminate)
    console.print(f"[green]Fleet stop solicitado[/green] root={result['root']}")


@runtime_fleet_app.command("pause")
def runtime_fleet_pause_cmd(
    root: Path | None = typer.Option(None, "--root", help="Raiz dos projetos; default: ~/.bauer/workspace"),
    config: Path | None = typer.Option(_fleet_config_option(), "--config", help="Config canônico: ~/.bauer/config.yaml"),
    models: Path | None = typer.Option(None, "--models", help="Registry canônico: ~/.bauer/models.yaml"),
):
    """Pausa o Autopilot em todos os projetos sem apagar tarefas."""
    fleet = _fleet_runtime(root, config, models)
    fleet.set_paused(True)
    console.print("[green]Fleet pausado[/green]")


@runtime_fleet_app.command("resume")
def runtime_fleet_resume_cmd(
    root: Path | None = typer.Option(None, "--root", help="Raiz dos projetos; default: ~/.bauer/workspace"),
    config: Path | None = typer.Option(_fleet_config_option(), "--config", help="Config canônico: ~/.bauer/config.yaml"),
    models: Path | None = typer.Option(None, "--models", help="Registry canônico: ~/.bauer/models.yaml"),
):
    """Retoma o Autopilot em todos os projetos."""
    fleet = _fleet_runtime(root, config, models)
    fleet.set_paused(False)
    console.print("[green]Fleet retomado[/green]")


@runtime_fleet_app.command("kill-switch")
def runtime_fleet_kill_switch_cmd(
    action: str = typer.Argument(..., help="on | off"),
    root: Path | None = typer.Option(None, "--root", help="Raiz dos projetos; default: ~/.bauer/workspace"),
    config: Path | None = typer.Option(_fleet_config_option(), "--config", help="Config canônico: ~/.bauer/config.yaml"),
    models: Path | None = typer.Option(None, "--models", help="Registry canônico: ~/.bauer/models.yaml"),
):
    """Ativa ou desativa o bloqueio global de trabalho autônomo."""
    fleet = _fleet_runtime(root, config, models)
    normalized = action.strip().lower()
    if normalized not in {"on", "off"}:
        console.print("[red]Uso:[/red] bauer runtime fleet kill-switch on|off")
        raise typer.Exit(code=1)
    fleet.set_kill_switch(normalized == "on")
    console.print(f"[green]Fleet kill-switch {normalized}[/green]")


@runtime_app.command("snapshot")
def runtime_snapshot_cmd(
    root: Path = typer.Option(Path("memory/runtime"), "--root"),
    destination: Path = typer.Option(..., "--destination", "-d"),
):
    """Cria snapshot consistente dos bancos operacionais do runtime."""
    from ..core.runtime.snapshot import SnapshotError, create_snapshot

    try:
        snapshot = create_snapshot(root, destination)
    except (OSError, SnapshotError) as exc:
        console.print(f"[red]Snapshot falhou:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]Snapshot verificado:[/green] {snapshot}")


@runtime_app.command("verify-snapshot")
def runtime_verify_snapshot_cmd(
    destination: Path = typer.Argument(...),
):
    """Verifica checksums e integridade de um snapshot sem modificá-lo."""
    from ..core.runtime.snapshot import SnapshotError, verify_snapshot

    try:
        manifest = verify_snapshot(destination)
    except SnapshotError as exc:
        console.print(f"[red]Snapshot inválido:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]Snapshot íntegro:[/green] {len(manifest['databases'])} banco(s)")


@runtime_app.command("restore-snapshot")
def runtime_restore_snapshot_cmd(
    destination: Path = typer.Argument(...),
    root: Path = typer.Option(Path("memory/runtime"), "--root"),
    confirm_stopped: bool = typer.Option(False, "--confirm-stopped"),
):
    """Restaura snapshot verificado; pare os serviços antes de confirmar."""
    from ..core.runtime.snapshot import SnapshotError, restore_snapshot

    if not confirm_stopped:
        console.print("[red]Recusado:[/red] pare o Bauer e informe --confirm-stopped.")
        raise typer.Exit(code=1)
    try:
        manifest = restore_snapshot(root, destination)
    except (OSError, SnapshotError, sqlite3.DatabaseError) as exc:
        console.print(f"[red]Restore falhou:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]Restore concluído:[/green] {len(manifest['databases'])} banco(s)")


@runtime_agents_app.command("list")
def runtime_agents_list_cmd():
    """Lista agents formais versionados do runtime."""
    from ..core.runtime import RuntimeAgentRegistry

    table = Table(title="Bauer Runtime Agents", show_lines=False)
    table.add_column("ID", style="cyan")
    table.add_column("Version")
    table.add_column("Runtime")
    table.add_column("Model")
    table.add_column("Permissions")
    for spec in RuntimeAgentRegistry().list():
        table.add_row(
            spec.id,
            spec.version,
            spec.runtime_adapter,
            f"{spec.provider}/{spec.model}" if spec.provider or spec.model else "-",
            ", ".join(spec.permissions),
        )
    console.print(table)


@runtime_agents_app.command("show")
def runtime_agents_show_cmd(
    agent_id: str = typer.Argument(...),
    version: str = typer.Option("", "--version"),
):
    """Mostra a AgentSpec formal."""
    import json

    from ..core.runtime import RuntimeAgentRegistry

    spec = RuntimeAgentRegistry().get(agent_id, version=version or None)
    if spec is None:
        console.print(f"[red]Agent nao encontrado:[/red] {agent_id}")
        raise typer.Exit(code=1)
    console.print(json.dumps(spec.to_dict(), ensure_ascii=False, indent=2), soft_wrap=True)


@runtime_agents_app.command("run")
def runtime_agents_run_cmd(
    agent_id: str = typer.Argument(...),
    message: str = typer.Argument(""),
    version: str = typer.Option("", "--version"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Registra uma run queued para um agent formal."""
    from ..core.runtime import RunManager, SessionManager

    session = SessionManager(root=state_dir).create_session(user_id="local", agent_id=agent_id)
    try:
        run = RunManager(root=state_dir).create_run_for_agent(
            agent_id=agent_id,
            version=version or None,
            session_id=session.id,
            input={"message": message},
        )
    except KeyError:
        console.print(f"[red]Agent nao encontrado:[/red] {agent_id}")
        raise typer.Exit(code=1)
    console.print(f"[green]queued[/green] {run.id} agent={run.agent_id} adapter={run.runtime_adapter}")


@runtime_teams_app.command("list")
def runtime_teams_list_cmd():
    """Lista times formais do runtime."""
    from ..core.runtime import TeamRegistry

    table = Table(title="Bauer Runtime Teams", show_lines=False)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Mode")
    table.add_column("Supervisor")
    table.add_column("Agents")
    table.add_column("Daily Budget")
    for team in TeamRegistry().list():
        table.add_row(
            team.id,
            str(team.coordination.get("mode") or "-"),
            str(team.coordination.get("supervisor") or "-"),
            ", ".join(team.agents),
            str(team.limits.get("max_daily_budget_usd") or "-"),
        )
    console.print(table)


@runtime_teams_app.command("show")
def runtime_teams_show_cmd(team_id: str = typer.Argument(...)):
    """Mostra a TeamSpec formal."""
    import json

    from ..core.runtime import TeamRegistry

    team = TeamRegistry().get(team_id)
    if team is None:
        console.print(f"[red]Team nao encontrado:[/red] {team_id}")
        raise typer.Exit(code=1)
    console.print(json.dumps(team.to_dict(), ensure_ascii=False, indent=2), soft_wrap=True)


@runtime_teams_app.command("delegate")
def runtime_teams_delegate_cmd(
    team_id: str = typer.Argument(...),
    from_agent: str = typer.Argument(...),
    to_agent: str = typer.Argument(...),
    message: str = typer.Argument(""),
    estimated_cost_usd: float = typer.Option(0.0, "--estimated-cost-usd"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Registra delegacao governada e cria uma run para o agent alvo."""
    from ..core.runtime import DelegationManager

    record = DelegationManager(root=state_dir).delegate(
        team_id=team_id,
        from_agent_id=from_agent,
        to_agent_id=to_agent,
        input={"message": message},
        estimated_cost_usd=estimated_cost_usd,
    )
    if record.status != "accepted":
        console.print(f"[red]denied[/red] {record.id} reason={record.reason}")
        raise typer.Exit(code=1)
    console.print(f"[green]delegated[/green] {record.id} run={record.run_id} to={record.to_agent_id}")


@runtime_teams_app.command("run")
def runtime_teams_run_cmd(
    team_id: str = typer.Argument(...),
    message: str = typer.Argument(...),
    config: Path = typer.Option(Path("config.yaml"), "--config"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
    session_id: str = typer.Option("", "--session-id"),
    estimated_cost_usd: float = typer.Option(0.0, "--estimated-cost-usd", min=0.0),
    autonomous: bool = typer.Option(False, "--autonomous"),
):
    """Executa um time Agno inteiro sob a governança do Bauer."""
    from ._runtime import monta_governanca
    from ..core.runtime import AgnoTeamOrchestrator, TeamOrchestrationError

    kernel, cfg = monta_governanca(config, state_dir, with_policy=True)
    orchestrator = AgnoTeamOrchestrator(
        kernel=kernel,
        config=cfg,
        root=state_dir,
        event_bus=kernel.bus,
    )
    try:
        result = orchestrator.run(
            team_id,
            message,
            session_id=session_id or None,
            estimated_cost_usd=estimated_cost_usd,
            autonomous=autonomous,
        )
    except TeamOrchestrationError as exc:
        console.print(f"[red]Team recusado:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    color = "green" if result.ok else "red"
    console.print(f"[{color}]{result.status}[/{color}] run={result.run_id}")
    if result.error:
        console.print(f"[red]{result.error}[/red]")
    if result.output:
        console.print(str(result.output))
    if not result.ok:
        raise typer.Exit(code=1)


@runtime_teams_app.command("budget")
def runtime_teams_budget_cmd(
    team_id: str = typer.Argument(...),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Mostra budget diário do team."""
    import json

    from ..core.runtime import DelegationManager

    status = DelegationManager(root=state_dir).team_budget_status(team_id)
    console.print(json.dumps(status, ensure_ascii=False, indent=2), soft_wrap=True)


@runtime_app.command("recover")
def runtime_recover_cmd(
    max_age_s: int = typer.Option(900, "--max-age-s", min=1),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Marca runs travadas como failed."""
    from ..agno_runtime import build_governance

    recovered = build_governance(None, root=str(state_dir), workspace="", with_policy=False).recover(max_age_s=max_age_s)
    if not recovered:
        console.print("[green]runtime recover[/green] nenhuma run travada encontrada")
        return
    table = Table(title="Recovered Runs", show_lines=False)
    table.add_column("run_id", style="cyan")
    table.add_column("status")
    table.add_column("error")
    for item in recovered:
        table.add_row(item["run_id"], item["status"], item.get("error") or "")
    console.print(table)


@runtime_app.command("wait-idle")
def runtime_wait_idle_cmd(
    timeout_s: int = typer.Option(600, "--timeout", min=0, help="Quanto esperar, em segundos"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Espera os pedidos em andamento terminarem; use antes de reiniciar ou atualizar."""
    import time

    from ..core.runtime import RunManager
    from ..turn_recovery import live_runs

    runs = RunManager(root=state_dir)
    deadline = time.monotonic() + timeout_s
    while busy := live_runs(runs):
        if time.monotonic() >= deadline:
            console.print(f"[yellow]ainda há {len(busy)} pedido(s) em andamento:[/yellow] {', '.join(busy[:5])}")
            raise typer.Exit(1)
        time.sleep(2)
    console.print("[green]nenhum pedido em andamento[/green]")


@runtime_app.command("kill-switch")
def runtime_kill_switch_cmd(
    action: str = typer.Argument(..., help="on | off | status"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
):
    """Liga/desliga bloqueio global de novas execucoes."""
    from ..core.runtime.resilience import RuntimeControl

    control = RuntimeControl(root=state_dir)
    normalized = action.strip().lower()
    if normalized in {"on", "enable", "enabled"}:
        record = control.set_kill_switch(True)
    elif normalized in {"off", "disable", "disabled"}:
        record = control.set_kill_switch(False)
    elif normalized == "status":
        record = {"enabled": control.kill_switch_enabled()}
    else:
        console.print("[red]Uso:[/red] bauer runtime kill-switch on|off|status")
        raise typer.Exit(code=1)
    state = "on" if record["enabled"] else "off"
    console.print(f"[green]kill-switch[/green] {state}")


@runtime_app.command("list")
def runtime_list_cmd(
    config: Path | None = typer.Option(None, "--config", help="Config; default: ~/.bauer/config.yaml"),
):
    """Lista adapters de runtime registrados."""
    from ..config_loader import load_config
    from ..core.runtime.adapters import list_runtime_adapters

    config = _runtime_config_path(config)
    cfg = load_config(config)
    configured = getattr(cfg.runtime, "adapters", {}) or {}
    default_adapter = getattr(cfg.runtime, "default_adapter", "agno")

    table = Table(title="Bauer Runtime Adapters", show_lines=False)
    table.add_column("Adapter", style="cyan")
    table.add_column("Registered")
    table.add_column("Enabled")
    table.add_column("Default")
    table.add_column("Mode")
    for name in sorted(set(list_runtime_adapters()) | set(configured)):
        adapter_cfg = configured.get(name, {}) if isinstance(configured, dict) else {}
        table.add_row(
            name,
            "yes" if name in list_runtime_adapters() else "no",
            "yes" if adapter_cfg.get("enabled", False) else "no",
            "yes" if name == default_adapter else "no",
            str(adapter_cfg.get("mode") or "-"),
        )
    console.print(table)


@runtime_app.command("test")
def runtime_test_cmd(
    adapter_name: str = typer.Argument(..., help="Adapter para testar, ex: agno"),
    config: Path | None = typer.Option(None, "--config", help="Config; default: ~/.bauer/config.yaml"),
):
    """Executa um smoke test basico de um runtime adapter."""
    from uuid import uuid4

    from ..config_loader import load_config
    from ..core.runtime.adapters import get_runtime_adapter

    config = _runtime_config_path(config)
    cfg = load_config(config)
    adapter = get_runtime_adapter(adapter_name, config=cfg)
    created = adapter.create_agent({"id": "runtime-test-agent", "name": "Runtime Test Agent"})
    session_id = f"runtime-test-session-{uuid4()}"
    result = adapter.run_agent(
        {
            "agent_id": created["agent_id"],
            "session_id": session_id,
            "user_id": "runtime-test-user",
            "task": "Responda um smoke test simples do Bauer Runtime.",
        }
    )
    if result.get("status") != "completed":
        console.print(f"[red]Runtime test falhou:[/red] {result}")
        raise typer.Exit(code=1)
    console.print(f"[green]ok[/green] adapter={adapter.name} run_id={result.get('run_id')}")
    console.print(str(result.get("output", "")))


@runtime_app.command("use")
def runtime_use_cmd(
    adapter_name: str = typer.Argument(..., help="Adapter para tornar default"),
    config: Path | None = typer.Option(None, "--config", help="Config; default: ~/.bauer/config.yaml"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Valida sem gravar o config"),
):
    """Define o adapter default com healthcheck e escrita transacional."""
    from ..config_admin import safe_update_config
    from ..config_loader import ConfigError, load_config
    from ..core.runtime.adapters import adapter_healthcheck, get_runtime_adapter, list_runtime_adapters

    normalized = adapter_name.strip().lower().replace("-", "_")
    if normalized not in list_runtime_adapters():
        console.print(f"[red]Adapter nao registrado:[/red] {adapter_name}")
        raise typer.Exit(code=1)

    try:
        config = _runtime_config_path(config)
        cfg = load_config(config)
        previous = str(getattr(cfg.runtime, "default_adapter", "agno"))
        adapter = get_runtime_adapter(normalized, config=cfg)
        health = adapter_healthcheck(adapter)
    except ConfigError as exc:
        console.print(f"[red]Config inválido:[/red] {exc}")
        raise typer.Exit(code=2)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        console.print(f"[red]Não foi possível preparar o adapter:[/red] {exc}")
        raise typer.Exit(code=1)

    health_status = str(health.get("status", "unknown")).lower()
    if health_status != "healthy":
        console.print(
            f"[red]Healthcheck falhou:[/red] adapter={normalized} "
            f"status={health_status} {health.get('error') or health.get('message') or ''}"
        )
        raise typer.Exit(code=1)

    if dry_run:
        console.print(f"[green]Healthcheck: healthy[/green] adapter={normalized}")
        console.print(f"[dim]Dry-run: não alterado {config}[/dim]")
        return

    try:
        backup = safe_update_config(
            config,
            patch={"runtime": {"default_adapter": normalized}},
        )
    except ConfigError as exc:
        console.print(f"[red]Config não alterado:[/red] {exc}")
        raise typer.Exit(code=2)

    console.print("[green]Runtime adapter alterado:[/green]")
    console.print(f"  anterior: {previous}")
    console.print(f"  novo:     {normalized}")
    console.print(f"\nConfig:\n  {config}")
    console.print("\nValidation:\n  OK")
    console.print(f"\nHealthcheck:\n  {normalized}: healthy")
    console.print(f"\n[dim]Backup: {backup}[/dim]")


def _runtime_supervise_args(
    *,
    workspace: Path,
    config: Path,
    models: Path,
    dispatcher: bool,
    cron: bool,
    outbox: bool,
    kanban: bool,
    dispatch_interval: int,
    cron_interval: int,
    outbox_interval: int,
    supervisor_interval: int,
    kanban_host: str,
    kanban_port: int,
    max_spawn: int,
    max_in_progress: int,
    max_jobs: int,
    delivery_limit: int,
    autopilot: bool,
) -> list[str]:
    args = [
        "--workspace", str(workspace),
        "--config", str(config),
        "--models", str(models),
        "--dispatch-interval", str(dispatch_interval),
        "--cron-interval", str(cron_interval),
        "--outbox-interval", str(outbox_interval),
        "--supervisor-interval", str(supervisor_interval),
        "--kanban-host", kanban_host,
        "--kanban-port", str(kanban_port),
        "--max-spawn", str(max_spawn),
        "--max-in-progress", str(max_in_progress),
        "--max-jobs", str(max_jobs),
        "--delivery-limit", str(delivery_limit),
    ]
    args.append("--dispatcher" if dispatcher else "--no-dispatcher")
    args.append("--cron" if cron else "--no-cron")
    args.append("--outbox" if outbox else "--no-outbox")
    args.append("--kanban" if kanban else "--no-kanban")
    args.append("--autopilot" if autopilot else "--no-autopilot")
    return args


def _runtime_specs_table(specs) -> Table:
    table = Table(title="Bauer Runtime Services", show_lines=False)
    table.add_column("Service", style="cyan")
    table.add_column("Enabled")
    table.add_column("Restart")
    table.add_column("Command")
    for spec in specs:
        table.add_row(
            spec.name,
            "yes" if spec.enabled else "no",
            "yes" if spec.restart else "no",
            " ".join(spec.command),
        )
    return table


@runtime_app.command("start")
def runtime_start_cmd(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
    config: Path | None = typer.Option(None, "--config", help="Config; default: ~/.bauer/config.yaml"),
    models: Path = typer.Option(Path("models.yaml"), "--models"),
    background: bool = typer.Option(True, "--background/--foreground", help="Roda supervisor em background ou prende este terminal"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Mostra o que seria iniciado sem subir processos"),
    dispatcher: bool = typer.Option(True, "--dispatcher/--no-dispatcher"),
    cron: bool = typer.Option(True, "--cron/--no-cron"),
    outbox: bool = typer.Option(True, "--outbox/--no-outbox"),
    kanban: bool = typer.Option(True, "--kanban/--no-kanban"),
    dispatch_interval: int = typer.Option(30, "--dispatch-interval"),
    cron_interval: int = typer.Option(60, "--cron-interval"),
    outbox_interval: int = typer.Option(30, "--outbox-interval"),
    supervisor_interval: int = typer.Option(5, "--supervisor-interval"),
    kanban_host: str = typer.Option("127.0.0.1", "--kanban-host"),
    kanban_port: int = typer.Option(8765, "--kanban-port"),
    max_spawn: int = typer.Option(1, "--max-spawn"),
    max_in_progress: int = typer.Option(1, "--max-in-progress"),
    max_jobs: int = typer.Option(10, "--max-jobs"),
    delivery_limit: int = typer.Option(20, "--delivery-limit"),
    autopilot: bool | None = typer.Option(
        None, "--autopilot/--no-autopilot",
        help="Ativa o controlador persistente; por padrão respeita autopilot.enabled",
    ),
):
    """Sobe o runtime always-on: dispatcher, cron, outbox e kanban."""
    import json as _json

    from ..config_loader import load_config
    from ..supervisor import RuntimeSupervisor

    config = _runtime_config_path(config)
    if autopilot is None:
        try:
            autopilot = bool(load_config(config).autopilot.enabled)
        except Exception:
            autopilot = False

    supervisor = RuntimeSupervisor(workspace, config=config, models=models)
    specs = supervisor.build_service_specs(
        dispatcher=dispatcher,
        cron=cron,
        outbox=outbox,
        kanban=kanban,
        dispatch_interval=dispatch_interval,
        cron_interval=cron_interval,
        outbox_interval=outbox_interval,
        kanban_host=kanban_host,
        kanban_port=kanban_port,
        max_spawn=max_spawn,
        max_in_progress=max_in_progress,
        max_jobs=max_jobs,
        delivery_limit=delivery_limit,
        autopilot=autopilot,
    )
    if dry_run and not background:
        console.print(_runtime_specs_table(specs))
        return
    args = _runtime_supervise_args(
        workspace=workspace,
        config=config,
        models=models,
        dispatcher=dispatcher,
        cron=cron,
        outbox=outbox,
        kanban=kanban,
        dispatch_interval=dispatch_interval,
        cron_interval=cron_interval,
        outbox_interval=outbox_interval,
        supervisor_interval=supervisor_interval,
        kanban_host=kanban_host,
        kanban_port=kanban_port,
        max_spawn=max_spawn,
        max_in_progress=max_in_progress,
        max_jobs=max_jobs,
        delivery_limit=delivery_limit,
        autopilot=autopilot,
    )
    if background:
        result = supervisor.start_background(args, dry_run=dry_run)
        if dry_run:
            console.print(_runtime_specs_table(specs))
            console.print(_json.dumps(result, ensure_ascii=False, indent=2), soft_wrap=True)
            return
        console.print(f"[green]Runtime supervisor iniciado[/green] pid={result['pid']}")
        console.print(f"[dim]Logs: {result['log_path']}[/dim]")
        return

    console.print("[green]Runtime supervisor iniciado em foreground[/green] Ctrl+C para parar.")
    supervisor.run_forever(specs, supervisor_interval=supervisor_interval)


@runtime_app.command("autopilot", hidden=True)
def runtime_autopilot_cmd(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
    config: Path | None = typer.Option(None, "--config", help="Config; default: ~/.bauer/config.yaml"),
    models: Path = typer.Option(Path("models.yaml"), "--models"),
    enabled: bool = typer.Option(False, "--enabled/--disabled"),
):
    """Processo interno do controlador persistente de missões."""
    from ..autopilot import AutopilotController
    from ..autopilot_planner import AutopilotPlanner
    from ..config_loader import load_config
    from ..core.runtime.resilience import any_kill_switch_enabled, kill_switch_roots

    config = _runtime_config_path(config)
    cfg = load_config(config)
    if enabled and not cfg.autopilot.enabled:
        cfg = cfg.model_copy(
            update={"autopilot": cfg.autopilot.model_copy(update={"enabled": True})}
        )
    if not cfg.autopilot.enabled:
        console.print("Autopilot desativado; use autopilot.enabled ou --enabled.")
        return

    roots = kill_switch_roots(workspace)
    planner = AutopilotPlanner()
    controller = AutopilotController(
        workspace,
        config=cfg,
        plan_fn=planner.decompose,
        kill_switch=lambda: any_kill_switch_enabled(roots),
    )
    controller.run_forever()


@runtime_app.command("autopilot-control")
def runtime_autopilot_control_cmd(
    action: str = typer.Argument(..., help="status | pause | resume | replan"),
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
):
    """Controla o autopilot de forma idempotente sem tocar em tarefas."""
    import json as _json

    from ..supervisor import RuntimeSupervisor

    runtime_dir = Path(workspace).resolve() / ".bauer_runtime"
    pause_file = runtime_dir / "AUTOPILOT_PAUSE"
    replan_file = runtime_dir / "AUTOPILOT_REPLAN"
    normalized = action.strip().lower()
    if normalized == "pause":
        runtime_dir.mkdir(parents=True, exist_ok=True)
        pause_file.write_text("operator_pause", encoding="utf-8")
    elif normalized == "resume":
        try:
            pause_file.unlink()
        except FileNotFoundError:
            console.print("[dim]Autopilot já estava retomado[/dim]")
    elif normalized == "replan":
        runtime_dir.mkdir(parents=True, exist_ok=True)
        replan_file.write_text("requested", encoding="utf-8")
    elif normalized != "status":
        console.print("[red]Uso:[/red] bauer runtime autopilot-control status|pause|resume|replan")
        raise typer.Exit(code=1)

    status = RuntimeSupervisor(workspace).status().to_public_dict()
    if normalized == "status":
        console.print(_json.dumps(status.get("autopilot") or {}, ensure_ascii=False, indent=2))
    else:
        console.print(f"[green]Autopilot {normalized} solicitado[/green]")


@runtime_app.command("supervise", hidden=True)
def runtime_supervise_cmd(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
    config: Path | None = typer.Option(None, "--config", help="Config; default: ~/.bauer/config.yaml"),
    models: Path = typer.Option(Path("models.yaml"), "--models"),
    dispatcher: bool = typer.Option(True, "--dispatcher/--no-dispatcher"),
    cron: bool = typer.Option(True, "--cron/--no-cron"),
    outbox: bool = typer.Option(True, "--outbox/--no-outbox"),
    kanban: bool = typer.Option(True, "--kanban/--no-kanban"),
    dispatch_interval: int = typer.Option(30, "--dispatch-interval"),
    cron_interval: int = typer.Option(60, "--cron-interval"),
    outbox_interval: int = typer.Option(30, "--outbox-interval"),
    supervisor_interval: int = typer.Option(5, "--supervisor-interval"),
    kanban_host: str = typer.Option("127.0.0.1", "--kanban-host"),
    kanban_port: int = typer.Option(8765, "--kanban-port"),
    max_spawn: int = typer.Option(1, "--max-spawn"),
    max_in_progress: int = typer.Option(1, "--max-in-progress"),
    max_jobs: int = typer.Option(10, "--max-jobs"),
    delivery_limit: int = typer.Option(20, "--delivery-limit"),
    autopilot: bool | None = typer.Option(None, "--autopilot/--no-autopilot"),
):
    """Processo interno que supervisiona os servicos do runtime."""
    from ..config_loader import load_config
    from ..supervisor import RuntimeSupervisor

    config = _runtime_config_path(config)
    if autopilot is None:
        try:
            autopilot = bool(load_config(config).autopilot.enabled)
        except Exception:
            autopilot = False

    supervisor = RuntimeSupervisor(workspace, config=config, models=models)
    specs = supervisor.build_service_specs(
        dispatcher=dispatcher,
        cron=cron,
        outbox=outbox,
        kanban=kanban,
        dispatch_interval=dispatch_interval,
        cron_interval=cron_interval,
        outbox_interval=outbox_interval,
        kanban_host=kanban_host,
        kanban_port=kanban_port,
        max_spawn=max_spawn,
        max_in_progress=max_in_progress,
        max_jobs=max_jobs,
        delivery_limit=delivery_limit,
        autopilot=autopilot,
    )
    supervisor.run_forever(specs, supervisor_interval=supervisor_interval)


@runtime_app.command("status")
def runtime_status_cmd(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
    as_json: bool = typer.Option(False, "--json"),
):
    """Mostra estado do supervisor e dos servicos supervisionados."""
    import json as _json

    from ..supervisor import RuntimeSupervisor

    status = RuntimeSupervisor(workspace).status().to_public_dict()
    if as_json:
        console.print(_json.dumps(status, ensure_ascii=False, indent=2), soft_wrap=True)
        return
    table = Table(title=f"Bauer Runtime - {workspace}", show_lines=False)
    table.add_column("Service", style="cyan")
    table.add_column("State")
    table.add_column("PID", justify="right")
    table.add_column("Alive")
    table.add_column("Restarts", justify="right")
    table.add_column("Log")
    console.print(
        f"[bold]Supervisor:[/bold] state={status['state']} "
        f"pid={status.get('supervisor_pid') or '-'} alive={status.get('supervisor_alive')}"
    )
    autopilot_status = status.get("autopilot")
    if isinstance(autopilot_status, dict):
        console.print(
            f"[bold]Autopilot:[/bold] state={autopilot_status.get('state', '-')} "
            f"goal={autopilot_status.get('goal_id') or '-'} "
            f"reason={autopilot_status.get('reason') or '-'}"
        )
    for service in status.get("services", []):
        table.add_row(
            str(service.get("name", "")),
            str(service.get("state", "")),
            str(service.get("pid") or "-"),
            "yes" if service.get("alive") else "no",
            str(service.get("restarts", 0)),
            str(service.get("log_path", "")),
        )
    console.print(table)


@runtime_app.command("stop")
def runtime_stop_cmd(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
    no_terminate: bool = typer.Option(False, "--no-terminate", help="Apenas escreve STOP; nao envia SIGTERM"),
):
    """Solicita parada do supervisor e encerra servicos supervisionados."""
    from ..supervisor import RuntimeSupervisor

    status = RuntimeSupervisor(workspace).request_stop(terminate=not no_terminate)
    console.print(f"[green]Stop solicitado[/green] state={status.get('state')} workspace={workspace}")


@runtime_app.command("restart")
def runtime_restart_cmd(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
    config: Path | None = typer.Option(None, "--config", help="Config; default: ~/.bauer/config.yaml"),
    models: Path = typer.Option(Path("models.yaml"), "--models"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    dispatcher: bool = typer.Option(True, "--dispatcher/--no-dispatcher"),
    cron: bool = typer.Option(True, "--cron/--no-cron"),
    outbox: bool = typer.Option(True, "--outbox/--no-outbox"),
    kanban: bool = typer.Option(True, "--kanban/--no-kanban"),
    autopilot: bool | None = typer.Option(None, "--autopilot/--no-autopilot"),
):
    """Para o runtime atual e sobe um novo supervisor em background."""
    from ..config_loader import load_config
    from ..supervisor import RuntimeSupervisor

    config = _runtime_config_path(config)
    if autopilot is None:
        try:
            autopilot = bool(load_config(config).autopilot.enabled)
        except Exception:
            autopilot = False

    supervisor = RuntimeSupervisor(workspace, config=config, models=models)
    if not dry_run:
        supervisor.request_stop(terminate=True)
    args = _runtime_supervise_args(
        workspace=workspace,
        config=config,
        models=models,
        dispatcher=dispatcher,
        cron=cron,
        outbox=outbox,
        kanban=kanban,
        dispatch_interval=30,
        cron_interval=60,
        outbox_interval=30,
        supervisor_interval=5,
        kanban_host="127.0.0.1",
        kanban_port=8765,
        max_spawn=1,
        max_in_progress=1,
        max_jobs=10,
        delivery_limit=20,
        autopilot=autopilot,
    )
    result = supervisor.start_background(args, dry_run=dry_run)
    console.print(f"[green]Runtime restart solicitado[/green] pid={result.get('pid') or '-'}")


@runtime_app.command("logs")
def runtime_logs_cmd(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
    service: str = typer.Option("supervisor", "--service", "-s"),
    lines: int = typer.Option(80, "--lines", "-n"),
):
    """Mostra as ultimas linhas de log do supervisor ou de um servico."""
    from ..supervisor import RuntimeSupervisor, tail_log

    supervisor = RuntimeSupervisor(workspace)
    status = supervisor.status().to_public_dict()
    if service == "supervisor":
        log_path = Path(status["runtime_dir"]) / "logs" / "supervisor.log"
    else:
        matches = [svc for svc in status.get("services", []) if svc.get("name") == service]
        if not matches:
            console.print(f"[red]Servico nao encontrado:[/red] {service}")
            raise typer.Exit(code=1)
        log_path = Path(str(matches[0].get("log_path", "")))
    for line in tail_log(log_path, lines=lines):
        console.print(line)


def _runtime_service_cfg(workspace: "Path | None" = None) -> "ProcessServiceConfig":  # noqa: F821
    from bauer.process_service import ProcessServiceConfig, pid_reader_from_supervisor_json
    ws = workspace or _PROJECT_WORKSPACE

    def _ws_fn(project_dir: "Path") -> "Path":
        p = Path(ws)
        return p if p.is_absolute() else project_dir / p

    entry_args = ["runtime", "supervise", "--workspace", str(ws)]
    return ProcessServiceConfig(
        service_name="bauer-runtime",
        task_name="BauerRuntime",
        description="Bauer Runtime — supervisor always-on (dispatcher, cron, outbox)",
        entry_args=entry_args,
        log_file=Path(ws) / ".bauer_runtime" / "logs" / "supervisor.log",
        pid_reader=pid_reader_from_supervisor_json(_ws_fn),
        cmdline_keyword="supervise",
    )


def _runtime_svc_manager(workspace: "Path | None" = None) -> "ProcessServiceManager":  # noqa: F821
    from bauer.process_service import ProcessServiceManager
    from ..paths import get_bauer_home
    return ProcessServiceManager(_runtime_service_cfg(workspace), project_dir=get_bauer_home())


@runtime_service_app.command("install", help="Instala E inicia o runtime como serviço do sistema")
def runtime_service_install(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
):
    try:
        msg = _runtime_svc_manager(workspace).install()
        console.print(f"[green]✓[/green] {msg}")
        console.print("Acompanhe: [bold]bauer runtime service status[/bold] | [bold]bauer runtime service logs[/bold]")
    except Exception as exc:
        console.print(f"[red]Erro:[/red] {exc}")
        raise typer.Exit(code=1)


@runtime_service_app.command("uninstall", help="Para e remove o serviço do runtime")
def runtime_service_uninstall(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
):
    try:
        console.print(f"[green]✓[/green] {_runtime_svc_manager(workspace).uninstall()}")
    except Exception as exc:
        console.print(f"[red]Erro:[/red] {exc}")
        raise typer.Exit(code=1)


@runtime_service_app.command("start", help="Inicia o serviço instalado do runtime")
def runtime_service_start(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
):
    try:
        console.print(f"[green]✓[/green] {_runtime_svc_manager(workspace).start()}")
    except Exception as exc:
        console.print(f"[red]Erro:[/red] {exc}")
        raise typer.Exit(code=1)


@runtime_service_app.command("stop", help="Para o serviço do runtime (mantém instalado)")
def runtime_service_stop(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
):
    try:
        console.print(f"[green]✓[/green] {_runtime_svc_manager(workspace).stop()}")
    except Exception as exc:
        console.print(f"[red]Erro:[/red] {exc}")
        raise typer.Exit(code=1)


@runtime_service_app.command("status", help="Estado do serviço: instalado, ativo, PID, uptime")
def runtime_service_status(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
):
    from bauer.process_service import format_uptime
    st = _runtime_svc_manager(workspace).status()
    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column(style="dim", width=14)
    table.add_column()
    table.add_row("Plataforma", st.platform)
    table.add_row("Instalado", "[green]sim[/green]" if st.installed else "[red]não[/red]")
    table.add_row("Ativo", "[green]sim[/green]" if st.running else "[red]não[/red]")
    if st.pid:
        table.add_row("PID", str(st.pid))
    if st.uptime_s is not None:
        table.add_row("Uptime", format_uptime(st.uptime_s))
    if st.memory_mb is not None:
        table.add_row("Memória", f"{st.memory_mb:.0f} MB")
    if st.detail:
        table.add_row("Obs", st.detail)
    console.print(Panel(table, title="bauer-runtime", border_style="blue"))
    if not st.installed:
        console.print("Instale com: [bold]bauer runtime service install[/bold]")


@runtime_service_app.command("logs", help="Últimas linhas de log do runtime supervisor")
def runtime_service_logs(
    workspace: Path = typer.Option(_PROJECT_WORKSPACE, "--workspace"),
    lines: int = typer.Option(50, "--lines", "-n"),
):
    console.print(_runtime_svc_manager(workspace).logs(lines=lines))
