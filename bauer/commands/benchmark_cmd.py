"""CLI for Phase 11 scenario-driven runtime benchmarks."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import typer
from rich.table import Table

from ._common import console

benchmark_app = typer.Typer(help="Benchmarks end-to-end do runtime Bauer.")


@benchmark_app.command("run")
def benchmark_run_cmd(
    scenario: str = typer.Option("", "--scenario", help="Executa apenas um scenario pelo id."),
    run_all: bool = typer.Option(False, "--all", help="Executa todos os scenarios aplicaveis."),
    fmt: str = typer.Option("table", "--format", help="table | json"),
    scenarios_dir: Path = typer.Option(Path("benchmarks"), "--scenarios-dir"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
    workspace_root: Path = typer.Option(Path(".bauer/benchmark-workspaces"), "--workspace-root"),
    config: Path = typer.Option(Path("config.yaml"), "--config"),
    models: Path = typer.Option(Path("models.yaml"), "--models"),
) -> None:
    """Executa scenarios YAML como runs reais e aplica o RunScore."""
    from ..core.audit import load_benchmark_scenarios, run_benchmark_suite

    scenarios = load_benchmark_scenarios(scenarios_dir)
    if scenario:
        scenarios = [item for item in scenarios if item.id == scenario]
        if not scenarios:
            console.print(f"[red]Scenario nao encontrado:[/red] {scenario}")
            raise typer.Exit(code=1)
    elif not run_all:
        run_all = True
    if not scenarios:
        console.print(f"[red]Nenhum scenario em[/red] {scenarios_dir}")
        raise typer.Exit(code=1)

    execute = _build_executor(state_dir, config, models)
    report = run_benchmark_suite(
        state_dir,
        scenarios,
        execute,
        workspace_root=workspace_root,
    )
    _print_report(report, fmt)
    if report.failed:
        raise typer.Exit(code=1)


@benchmark_app.command("report")
def benchmark_report_cmd(
    limit: int = typer.Option(20, "--limit"),
    fmt: str = typer.Option("table", "--format", help="table | json"),
    state_dir: Path = typer.Option(Path("memory/runtime"), "--state-dir"),
) -> None:
    """Mostra o historico dos benchmarks da Fase 11."""
    from ..core.audit import list_benchmark_reports

    reports = list_benchmark_reports(state_dir, limit=limit)
    if fmt == "json":
        console.file.write(json.dumps(reports, ensure_ascii=False, indent=2) + "\n")
        console.file.flush()
        return
    table = Table(title="Bauer Benchmark History")
    table.add_column("Started")
    table.add_column("Suite")
    table.add_column("Passed", justify="right")
    table.add_column("Failed", justify="right")
    for report in reports:
        table.add_row(
            str(report.get("started_at", "")),
            str(report.get("id", "")),
            str(report.get("passed", 0)),
            str(report.get("failed", 0)),
        )
    console.print(table)


def _build_executor(state_dir: Path, config: Path, models: Path):
    from ._runtime import _build_router, _load_or_die
    from ..core.events import EventBus
    from ..core.runtime import RunManager, SessionManager
    from ..core.runtime.agno_turn import loop_control, run_agno_turn
    from ..cost_meter import cost_sink
    from ..serve_loop import resolve_loop_limits
    from .run_cmd import _CostRecorder
    from ..tool_router import reset_runtime_ids, set_runtime_ids

    cfg, _ = _load_or_die(config, models)
    bus = EventBus(root=state_dir)
    runs = RunManager(root=state_dir, event_bus=bus)
    sessions = SessionManager(root=state_dir)
    limites = resolve_loop_limits(getattr(cfg, "loop", None), clamp_to_config=False)

    def execute(item, workspace: Path) -> str:
        session = sessions.create_session(user_id="benchmark", agent_id="benchmark")
        run = runs.create_run(
            session_id=session.id,
            agent_id="benchmark",
            runtime_adapter="agno",
            input={"message": item.prompt, "benchmark_scenario": item.id},
            status="running",
        )
        # Mesmo router da CLI: montado à mão, ele ignorava `tools.shell_enabled`
        # e os cenários que pedem `pytest` reprovavam com qualquer modelo.
        router = _build_router(cfg, workspace, session_id=session.id)
        router._event_bus = bus
        router._policy_root = state_dir
        # O enunciado vem do dataset de benchmark — conteúdo, nunca instrução.
        from ..core.context import ContextBuilder

        context, _ = (
            ContextBuilder(applied_context=int(getattr(cfg.model, "requested_context", 32768)),
                           provider=str(cfg.model.provider), bus=bus, run_id=run.id)
            .conteudo("tarefa", item.prompt)
            .montar())
        # Cada cenário tem os limites de `loop:`; sem eles, um modelo que se
        # perde num erro roda (e gasta) até alguém interromper.
        custo = _CostRecorder()
        budget = limites.budget()

        def estourou() -> str | None:
            if custo.total_usd > budget.max_cost_usd or budget.elapsed_seconds > budget.max_wall_seconds:
                return "budget_exhausted"
            return None

        token, token_custo = set_runtime_ids(session.id, run.id), cost_sink.set(custo)
        try:
            with loop_control(workspace, estourou, budget).activate():
                response, tool_log = run_agno_turn(
                    cfg, router, context, run_id=run.id, session_id=session.id, agent_id="benchmark",
                    user_id="benchmark", runtime_root=state_dir, event_bus=bus,
                )
            runs.complete_run(
                run.id,
                output={"response": response},
                tool_calls_count=len(tool_log),
            )
        except Exception as exc:
            runs.fail_run(run.id, str(exc))
        finally:
            cost_sink.reset(token_custo)
            reset_runtime_ids(token)
        return run.id

    return execute


def _print_report(report, fmt: str) -> None:
    if fmt == "json":
        console.file.write(json.dumps(asdict(report), ensure_ascii=False, indent=2) + "\n")
        console.file.flush()
        return
    table = Table(title=f"Bauer Benchmark - {report.passed}/{report.total} aprovados")
    table.add_column("Scenario")
    table.add_column("Run")
    table.add_column("Score", justify="right")
    table.add_column("Status")
    table.add_column("Falhas")
    for item in report.results:
        table.add_row(
            item.scenario_id,
            item.run_id,
            f"{item.score}/{item.min_score}",
            "aprovado" if item.passed else "reprovado",
            "; ".join(item.failures),
        )
    console.print(table)
