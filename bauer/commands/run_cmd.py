r"""`bauer run` — entrada autônoma única: roda uma tarefa de ponta a ponta.

A porta da frente para "faça isso do início ao fim, sem eu ter que confirmar
cada passo". Fachada FINA (plano 022): a máquina de rodadas mora em
``serve_loop.run_loop_rounds`` (a MESMA da UI web), a governança no Kernel
(``kernel.execute`` quando ``kernel.enabled``), e este módulo só monta o
contexto, mostra os limites em PT e traduz o desfecho em exit code.

    cd C:\caminho\do\projeto
    bauer run "implemente o cadastro, rode os testes e corrija ate passar"

Decisões de segurança:
- workspace = CWD (recusa raiz/home/~/.bauer via ``is_sensitive_dir``);
- config = ``paths.config_path()`` (canônico) — NUNCA o ``config.yaml`` que
  por acaso exista na pasta do projeto;
- custo é ESTIMADO (o banner deixa explícito); tempo + nº de tools são os
  guardrails primários.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time

import typer

from ._common import console

# Exit codes (contrato estável — testado):
EXIT_OK = 0           # tarefa concluída (modelo confirmou)
EXIT_INCOMPLETE = 2   # parou sem concluir (budget/kill-switch/erro)
EXIT_INTERRUPTED = 130  # Ctrl+C


def _write_gate_receipt(
    gov, kernel, stop_reason: str | None, *, budget=None, cost_recorder=None
) -> None:
    """Persist a machine-readable proof after a successful governed run.

    The dispatcher owns the receipt lifecycle (including removing stale files
    before starting a worker). This producer only creates a new receipt when
    every execution, gate, and correlation prerequisite is present.
    """
    receipt_path = os.environ.get("BAUER_GATE_RECEIPT_PATH", "").strip()
    if not receipt_path:
        return
    if (
        gov is None
        or not bool(getattr(gov, "governed", False))
        or not bool(getattr(gov, "ok", False))
        or stop_reason != "completed"
        or kernel is None
    ):
        return

    evaluator = getattr(kernel, "evaluator", None)
    gates = getattr(evaluator, "gates", None) if evaluator is not None else None
    if not gates:
        return

    task_id = os.environ.get("BAUER_KANBAN_TASK", "").strip()
    claim_id = os.environ.get("BAUER_KANBAN_CLAIM_ID", "").strip()
    dispatcher_run_id = os.environ.get("BAUER_KANBAN_RUN_ID", "").strip()
    kernel_run_id = str(getattr(gov, "run_id", "") or "").strip()
    if not all((task_id, claim_id, dispatcher_run_id, kernel_run_id)):
        return

    gate_names = [str(getattr(gate, "name", "gate") or "gate").strip() for gate in gates]
    if not gate_names or any(not name for name in gate_names):
        return

    receipt = {
        "schema": "bauer.gate-receipt.v1",
        "version": 1,
        "kernel_run_id": kernel_run_id,
        "kanban_task_id": task_id,
        "kanban_claim_id": claim_id,
        "dispatcher_run_id": dispatcher_run_id,
        "gate_names": gate_names,
        "status": "passed",
    }
    if budget is not None and cost_recorder is not None:
        snapshot = budget.snapshot()
        receipt.update({
            "cost_usd": round(float(snapshot.cost_usd), 6),
            "tool_calls": int(snapshot.tool_calls),
            "elapsed_seconds": round(float(snapshot.elapsed_seconds), 3),
            "llm_calls": int(cost_recorder.calls),
            "cost_known": cost_recorder.unknown_usage_calls == 0,
        })

    destination = Path(receipt_path)
    temp_path: str | None = None
    try:
        fd, temp_path = tempfile.mkstemp(
            prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent)
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(receipt, stream, ensure_ascii=False, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, destination)
    except BaseException:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError as cleanup_exc:
                from ..logging_config import log_suppressed

                log_suppressed("run_cmd.gate_receipt.cleanup", cleanup_exc)
        raise


def _write_usage_report(path: str, budget, cost_recorder) -> None:
    """Consumo do run para quem o supervisiona, inclusive quando ele falha."""
    if not path:
        return
    snapshot = budget.snapshot()
    try:
        Path(path).write_text(json.dumps({
            "cost_usd": round(float(cost_recorder.total_usd), 6),
            "cost_known": cost_recorder.unknown_usage_calls == 0,
            "llm_calls": int(cost_recorder.calls),
            "tool_calls": int(snapshot.tool_calls),
        }), encoding="utf-8")
    except OSError as exc:
        # Sem relatório o supervisor cobra o teto inteiro da task.
        from ..logging_config import log_suppressed

        log_suppressed("run_cmd.usage_report", exc)


class _CostRecorder:
    """Sink do cost_meter para o `bauer run`: acumula o custo REAL de cada LLM
    call para alimentar o guardrail --max-cost e o display de custo. Mesmo
    contrato do sink do serve (provider, model, usage, cost_usd)."""

    def __init__(self) -> None:
        self.total_usd = 0.0
        self.calls = 0
        self.unknown_usage_calls = 0

    def __call__(self, provider: str, model: str, usage: dict, cost_usd: float) -> None:
        self.calls += 1
        known_usage_keys = {
            "cost", "prompt_tokens", "completion_tokens", "total_tokens",
            "input_tokens", "output_tokens", "promptTokens", "completionTokens",
        }
        if not (isinstance(usage, dict) and known_usage_keys.intersection(usage)):
            from ..usage_pricing import provider_e_local

            if provider_e_local(provider):
                self.total_usd += float(cost_usd or 0.0)
                return
            self.unknown_usage_calls += 1
        self.total_usd += float(cost_usd or 0.0)


def run(
    task: str = typer.Argument("", help="A tarefa a executar de ponta a ponta"),
    workspace: Path = typer.Option(None, "--workspace", help="Pasta de trabalho (padrão: pasta atual)"),
    config: Path = typer.Option(None, "--config", help="config.yaml (padrão: ~/.bauer/config.yaml canônico)"),
    models: Path = typer.Option(None, "--models", help="models.yaml"),
    model: str = typer.Option("", "--model", help="Sobrescreve o modelo do config"),
    max_minutes: int = typer.Option(None, "--max-minutes", help="Teto de tempo (min)"),
    max_tool_calls: int = typer.Option(None, "--max-tool-calls", help="Teto de chamadas de ferramenta"),
    max_cost: float = typer.Option(None, "--max-cost", help="Teto de custo ESTIMADO (US$)"),
    approval: str = typer.Option(None, "--approval", help="threshold | deny_all | yolo"),
):
    """Executa uma tarefa autônoma até concluir, sem confirmar cada passo.

    Usa a PASTA ATUAL como workspace e o config canônico do Bauer
    (~/.bauer/config.yaml), ignorando qualquer config.yaml do projeto. Mostra os
    limites efetivos antes de começar; o custo exibido é ESTIMADO.

    Exemplos:
      bauer run "implemente a feature X, rode os testes e corrija ate passar"
      bauer run "refatore o modulo Y" --max-minutes 15 --approval yolo
    """
    if not task.strip():
        from ..ui import notice
        console.print(notice(
            "informe a tarefa.",
            kind="error",
            hint='Exemplo: bauer run "faca X"',
        ))
        raise typer.Exit(code=1)

    from ..paths import config_path as _canonical_config, get_bauer_home
    from ..projects_registry import is_sensitive_dir

    ws = (workspace or Path.cwd()).resolve()
    if is_sensitive_dir(ws):
        from ..ui import notice
        console.print(notice(
            "Recusando rodar em pasta sensível",
            str(ws),
            kind="blocked",
            hint="Entre na pasta de um projeto (não a raiz, sua home ou ~/.bauer).",
        ))
        raise typer.Exit(code=1)

    cfg_path = config or _canonical_config()
    models_path = models or (get_bauer_home() / "models.yaml")

    from ._runtime import (
        _apply_ollama_runtime, _build_client, _build_router, _load_or_die,
        heuristic_route_kit,
    )
    try:
        cfg, _reg = _load_or_die(cfg_path, models_path)
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        from ..ui import notice
        console.print(notice("Falha ao carregar a configuração", str(exc), kind="error"))
        raise typer.Exit(code=1)

    # A preferência é aplicada depois da configuração efetiva ser conhecida e
    # antes de qualquer banner. Assim `bauer run` não volta a ter visual próprio.
    try:
        from ..ui_boot import aplicar_preferencia_de_cor
        aplicar_preferencia_de_cor(console, cfg.ui)
    except Exception:
        # Interface é melhor esforço; o run não pode perder governança por isso.
        pass

    # Limites: CLI é dona da máquina → override SUBSTITUI o config (clamp=False).
    from ..serve_loop import resolve_loop_limits
    overrides = {"max_minutes": max_minutes, "max_tool_calls": max_tool_calls,
                 "max_cost_usd": max_cost, "approval_mode": approval}
    try:
        limits = resolve_loop_limits(cfg.loop, overrides, clamp_to_config=False)
    except ValueError as exc:
        from ..ui import notice
        console.print(notice("Limite inválido", str(exc), kind="error"))
        raise typer.Exit(code=1)

    # Isolamento (S12 nível 1): quando o contrato pede `isolation: worktree`, o
    # agente passa a trabalhar num branch dedicado e o master não é tocado. A
    # regra vem do CONTRATO, não é geral — isolar todo run quebraria o fluxo de
    # fix pequeno direto no master. Sem contrato, nada muda.
    from ..core.workspace import preparar as _preparar_ambiente
    from ..core.workspace.isolation import contrato_do_workspace
    from uuid import uuid4 as _uuid4

    # Estado de GOVERNANÇA fica no repo, não no worktree. O isolamento troca
    # onde o TRABALHO acontece; runs, kill-switch, aprovações e orçamento não
    # podem ir junto. Iam: `ws` era reatribuído para o worktree logo abaixo e o
    # `root` do Kernel saía dali — o que significava (a) histórico de run
    # destruído junto com o worktree descartável e, pior, (b) o kill-switch que
    # o usuário liga no repo INVISÍVEL para o run isolado, que é exatamente o
    # run que mais precisa poder ser parado.
    # Dispatcher shares a per-run Kernel store outside the worker workspace so
    # it can independently verify custody. Consume and remove the private path
    # before constructing tools; worker code must not inherit it.
    _root_gov = os.environ.pop("BAUER_KERNEL_RUNTIME_ROOT", "") or str(
        ws / "memory" / "runtime"
    )
    # As pastas de parada também saem do ambiente antes de existir ferramenta.
    from ..core.runtime.resilience import (
        KILL_SWITCH_ROOTS_ENV, any_kill_switch_enabled,
    )
    _stop_roots = [p for p in os.environ.pop(KILL_SWITCH_ROOTS_ENV, "").split(os.pathsep) if p]
    # Mesmo cuidado: quem supervisiona lê o consumo, a task não vê o caminho.
    _usage_path = os.environ.pop("BAUER_USAGE_REPORT_PATH", "").strip()
    from ..core.events.bus import EventBus
    from ..core.runtime.state_store import JsonlStateStore
    _bus = EventBus(store=JsonlStateStore(_root_gov))

    _run_slug = f"run-{_uuid4().hex[:10]}"
    _contrato = contrato_do_workspace(ws)
    _iso = _preparar_ambiente(ws, _contrato, run_id=_run_slug, bus=_bus)
    if _iso.aviso:
        from ..ui import status_line
        console.print(status_line(str(_iso.aviso), kind="warning"))
    if _iso.isolado:
        console.print(f"[dim]worktree:[/dim] {_iso.worktree.branch} "
                      f"[dim]({_iso.workspace})[/dim]")
        ws = _iso.workspace   # tudo abaixo — router, contexto, gates — usa o worktree

    model_name = (model or cfg.model.name).strip()
    provider_efetivo = cfg.model.provider
    client = _build_client(cfg)

    # Roteamento por tier — `bauer run` ignorava `model.profiles` e usava sempre
    # `model.name`, então quem configurou coding/heavy via os tiers valerem no
    # `bauer agent` e no serve, mas NÃO no caminho mais autônomo.
    #
    # Classifica UMA vez, pela tarefa, e fixa o modelo do tier para o run
    # inteiro: aqui o objetivo não muda entre rodadas, e trocar de modelo no
    # meio de um laço sem supervisão só tornaria o resultado irreprodutível.
    # `--model` explícito continua vencendo — flag do usuário acima de heurística.
    if not model:
        _perfis, _cliente_do_provider = heuristic_route_kit(cfg)
        if _perfis:
            from ..routing_runtime import decide_route
            _rota = decide_route(task, _perfis, cfg)
            _perfil = _perfis.get(_rota.profile)
            _alvo = getattr(_perfil, "model", "") if _perfil else ""
            if _alvo:
                _prov = getattr(_perfil, "provider", "") or cfg.model.provider
                _c = client if _prov == cfg.model.provider else _cliente_do_provider(_prov)
                if _c is not None:
                    client, model_name, provider_efetivo = _c, _alvo, _prov
                    console.print(
                        f"[dim]Tier [bold]{_rota.profile}[/bold] → {_alvo} ({_prov})"
                        f" — {_rota.reason}[/dim]"
                    )
                else:
                    console.print(
                        f"[yellow]Tier '{_rota.profile}' pede provider "
                        f"'{_prov}', que não subiu — seguindo com {model_name}.[/yellow]"
                    )

    router = _build_router(cfg, ws, llm_client=client, event_bus=_bus)

    from ..core.runtime.agno_turn import fallback_targets, run_agno_round
    fallbacks = fallback_targets(cfg, (provider_efetivo, model_name))
    if fallbacks:
        console.print(f"[dim]Fallback: {len(fallbacks)} modelo(s).[/dim]")

    # Contexto do turno (mesmo padrão do serve): system prompt do router.
    from ..agent import _build_system_prompt
    applied_context = int(getattr(cfg.model, "requested_context", 0) or 8192)
    # O contexto aplicado precisa CHEGAR ao Ollama: sem `options.num_ctx` na
    # requisição ele usa o próprio default (bem menor) e TRUNCA o prompt em
    # silêncio — o `bauer run` calculava 32768, exibia 32768 e mandava nada.
    # Sintoma: prompt grande volta com resposta vazia. Só `bauer chat` e
    # `bauer agent` faziam essa atribuição; serve e run ficavam de fora.
    _apply_ollama_runtime(client, cfg, applied_context)
    from ..core.context import ContextBuilder

    ctx, _ = (ContextBuilder(applied_context=applied_context, bus=_bus,
                             run_id=_run_slug)
              .instrucao("seguranca", _build_system_prompt(router))
              .montar())

    # Kernel: governa quando ligado no config (mesma admissão da web). Flag
    # desligada = None; ligada e com wiring quebrado = GovernanceWiringError — o
    # loop autônomo é o ÚLTIMO lugar onde rodar ingovernado em silêncio serve.
    from ..agno_runtime import build_governance, require_governance
    # root EXPLÍCITO, atado ao workspace. O default de build_governance é
    # "memory/runtime" RELATIVO ao cwd do processo — que por acaso coincide com
    # o workspace no uso normal, mas é acidente, não contrato: basta o processo
    # ter cwd diferente da pasta alvo para os runs irem parar noutro lugar. Foi
    # o que quebrou 4 testes ao ligar o Kernel por default: todos compartilhavam
    # o store do repo, acumulavam runs não-terminais e batiam em
    # "max parallel runs reached: 3/3".
    # `root` é o do REPO (`_root_gov`) e `workspace` é onde o trabalho acontece
    # — iguais sem isolamento, diferentes com worktree. É a separação que faz o
    # kill-switch continuar valendo e os gates rodarem no lugar certo.
    kernel = require_governance(
        cfg,
        lambda: build_governance(cfg, root=_root_gov, workspace=str(ws), bus=_bus),
        label="bauer run",
    )

    # Aprovação headless (o /loop nunca para pra perguntar; o modo controla o
    # que é auto-aprovado vs. auto-negado).
    from ..headless_approval import HeadlessApprovalConfig, HeadlessApprovalEngine
    engine = HeadlessApprovalEngine(HeadlessApprovalConfig(
        mode=limits.approval_mode,
        risk_threshold=float(getattr(cfg.loop, "approval_risk_threshold", 0.4)),
    ))

    _banner(ws, model_name, provider_efetivo, limits, kernel is not None,
            terminal=bool(cfg.tools.shell_enabled))

    from ..serve_loop import run_loop_rounds
    budget = limits.budget()

    kill_control = None
    if kernel is not None:
        from ..core.runtime.resilience import RuntimeControl
        kill_control = RuntimeControl(store=kernel.runs.store)

    def _turn_fn():
        return run_agno_round(
            cfg, router, ctx, provider=provider_efetivo, model=model_name, fallbacks=fallbacks,
            run_id=run_id_ativo, agent_id="cli.run", user_id="cli",
            runtime_root=_root_gov, event_bus=_bus, chatgpt_client=client,
        )

    def _should_stop():
        if any_kill_switch_enabled(_stop_roots) or (
            kill_control is not None and kill_control.kill_switch_enabled()
        ):
            return "kill_switch"
        return None

    # O laço confere os limites entre rodadas; o controle os confere também
    # DENTRO da rodada (cada evento do Agno e cada tool), senão uma rodada longa
    # passaria do tempo ou do teto de tools sem ninguém olhar.
    from ..autonomous_budget import limit_or_none
    from ..execution_control import ExecutionControl
    run_id_ativo = _run_slug

    def _motivo_de_parada() -> str | None:
        _flush_cost_to_budget()
        return _should_stop() or ("budget_exhausted" if budget.is_exhausted else None)

    controle = ExecutionControl(
        workspace=ws,
        check_callback=_motivo_de_parada,
    )
    controle.tool_timeout_cancels = False
    controle.max_tool_calls = limit_or_none(budget.max_tool_calls)

    # Custo REAL por rodada → budget. Sem este sink, budget.consume_cost() nunca
    # era chamado: o guardrail --max-cost não disparava e o display mostrava
    # sempre ~US$ 0.000 (o banner promete "OU ~US$ X ESTIMADO"). Mesmo padrão do
    # /loop da web (server._loop_worker): cost_sink acumula, on_round consome o
    # delta no budget.
    from ..cost_meter import cost_sink
    _cost = _CostRecorder()
    _cost_token = cost_sink.set(_cost)
    _last_cost = 0.0

    # Sinais de estagnação ENTRE rodadas (§13): reversão de alterações e janela
    # crescendo sobre um disco que não muda. Os guardrails de chamada não pegam
    # nenhum dos dois — cada chamada é legítima; o que está errado é a sequência.
    from ..progress_signals import SinaisDeProgresso
    _sinais = SinaisDeProgresso(ws, ctx=ctx, bus=_bus)

    def _flush_cost_to_budget() -> None:
        nonlocal _last_cost
        delta = _cost.total_usd - _last_cost
        _last_cost = _cost.total_usd
        if delta > 0:
            try:
                budget.consume_cost(delta)
            except Exception as exc:  # esgotou: run_loop_rounds encerra no topo
                from ..logging_config import log_suppressed
                log_suppressed("run_cmd.consume_cost", exc)

    def _on_round(n: int, text: str, tl: list) -> None:
        nonlocal rounds
        rounds = n
        _flush_cost_to_budget()
        for _aviso in _sinais.rodada(n, text, tl):
            # Avisa, não interrompe: quem para o laço é o orçamento. Um detector
            # heurístico com poder de matar a tarefa erraria contra refatoração
            # grande, que passa por estados intermediários iguais a estes.
            from ..ui import status_line
            console.print(status_line(_aviso.message, kind="warning"))
            ctx.add_user(_aviso.message)
        _print_round(n, budget, tl)

    router._approval_callback = engine.make_approval_callback()
    from ..agno_runtime import CANCELLED, run_governed
    # None = o executor ainda não rodou. Distingue "a governança barrou antes de
    # começar" de "o laço rodou e terminou assim" — com execute(), um deny de
    # policy devolve run terminal SEM chamar o executor.
    stop_reason: str | None = None
    rounds = 0

    def _rodar_loop(payload: dict | None = None) -> dict:
        """O laço de rodadas como EXECUTOR do Kernel.

        Com custódia (``kernel.execute``), quem decide ``completed`` é o Kernel,
        depois dos gates — e não este código. Antes o ``bauer run`` admitia via
        ``kernel.admit()`` e fechava o run com ``runs.complete_run()``: o caller
        declarando sucesso, exatamente o que o harness precisa impedir. Medido:
        o Evaluator NUNCA rodava no caminho mais autônomo do Bauer.

        ``replan_feedback`` no payload é o motivo do gate reprovado — vira nudge
        para o laço corrigir o rumo na próxima passada, dentro do orçamento que
        sobrou (o ``budget`` é o mesmo objeto, então replan não ganha crédito
        novo: se acabou, a passada seguinte encerra no topo).
        """
        nonlocal stop_reason, rounds, run_id_ativo
        run_id_ativo = str((payload or {}).get("run_id") or _run_slug)
        before_cost, before_calls = _cost.total_usd, _cost.calls
        before_unknown = _cost.unknown_usage_calls
        before_tools = budget.snapshot().tool_calls
        started = time.monotonic()
        feedback = (payload or {}).get("replan_feedback")
        if feedback:
            ctx.add_user(f"A validação reprovou o resultado anterior: {feedback}\n"
                         f"Corrija isso e conclua.")

        def metrics(last_text: str) -> dict:
            # Partial consumption also belongs to failed or interrupted turns.
            _flush_cost_to_budget()
            snap = budget.snapshot()
            return {"output": last_text, "tool_calls_count": snap.tool_calls - before_tools,
                    "cost_estimate": round(_cost.total_usd - before_cost, 6),
                    "usage_known": _cost.calls > before_calls and _cost.unknown_usage_calls == before_unknown,
                    "llm_calls_count": _cost.calls - before_calls,
                    "elapsed_seconds": round(time.monotonic() - started, 3)}

        try:
            with controle.activate():
                stop_reason, rounds, last_text, _tool_log = run_loop_rounds(
                    goal=task, ctx=ctx, turn_fn=_turn_fn, budget=budget,
                    should_stop=_should_stop, on_round=_on_round,
                    max_rounds=limits.max_rounds,
                )
        except KeyboardInterrupt as exc:
            stop_reason = "interrupted"
            exc.partial_metrics = metrics("")  # type: ignore[attr-defined]
            raise
        except Exception as exc:
            stop_reason = "executor_error"
            return {**metrics(""), "status": "failed", "error": str(exc)}
        out = metrics(last_text)
        if stop_reason == "cancelled":
            # O Agno captura o Ctrl+C e o devolve como run cancelado.
            stop_reason = "interrupted"
            return {**out, "status": CANCELLED, "error": "interrompido pelo usuário (Ctrl+C)"}
        if stop_reason == "kill_switch":
            # cancelamento, não falha — o Kernel trata terminal sem retry/replan
            return {**out, "status": CANCELLED, "error": "runtime kill switch ativo"}
        if stop_reason != "completed":
            return {**out, "status": "failed", "error": f"bauer run parou: {stop_reason}"}
        return out

    gov = None
    try:
        run_input = {"endpoint": "bauer run", "workspace": str(ws)}
        if all(os.environ.get(key, "").strip() for key in (
            "BAUER_KANBAN_TASK", "BAUER_KANBAN_CLAIM_ID", "BAUER_KANBAN_RUN_ID"
        )):
            run_input["autopilot_dispatch"] = {
                "task_id": os.environ["BAUER_KANBAN_TASK"],
                "claim_id": os.environ["BAUER_KANBAN_CLAIM_ID"],
                "dispatcher_run_id": os.environ["BAUER_KANBAN_RUN_ID"],
                "gate_names": [
                    str(getattr(gate, "name", "gate") or "gate")
                    for gate in getattr(getattr(kernel, "evaluator", None), "gates", [])
                ],
            }
        gov = run_governed(kernel, _rodar_loop, agent_id="cli.run", task=task,
                           input=run_input, runtime_adapter="agno",
                           # Laço sem supervisão: ninguém entre os turnos.
                           # Ver RunRequest.autonomous.
                           autonomous=True)
        if gov.blocked_before_start:
            motivo = gov.error or gov.policy_reason or gov.status
            from ..ui import notice
            console.print(notice("Bloqueado antes de iniciar", str(motivo), kind="blocked"))
            stop_reason = "bloqueado"
        elif gov.status == CANCELLED and stop_reason == "completed":
            stop_reason = "interrupted"
        elif not gov.ok and gov.governed and stop_reason == "completed":
            # o veredito do Kernel VENCE o do laço: gate reprovado derruba um
            # "completed" que o laço achava que tinha conquistado
            stop_reason = "validacao_reprovou"
            from ..ui import notice
            console.print(notice("Validação reprovou", str(gov.error or ""), kind="warning"))
    finally:
        cost_sink.reset(_cost_token)
        _write_usage_report(_usage_path, budget, _cost)
        controle.close()
        router._approval_callback = None
        if _iso.isolado:
            from ..core.workspace import finalizar as _finalizar_ambiente
            _artefato = _finalizar_ambiente(
                _iso, objetivo=task[:120], sucesso=(stop_reason == "completed"),
                bus=_bus, run_id=_run_slug)
            if _artefato:
                console.print(f"[dim]artefato:[/dim] {_artefato}")

    try:
        _write_gate_receipt(gov, kernel, stop_reason, budget=budget, cost_recorder=_cost)
    except Exception as exc:
        console.print(f"[red]Não foi possível gravar a prova do quality gate:[/red] {exc}")
        stop_reason = "gate_receipt_write_failed"

    _summary(stop_reason or "completed", rounds, budget)

    if stop_reason == "interrupted":
        raise typer.Exit(code=EXIT_INTERRUPTED)
    if stop_reason != "completed":
        raise typer.Exit(code=EXIT_INCOMPLETE)
    raise typer.Exit(code=EXIT_OK)


def _banner(ws: Path, model: str, provider: str, limits, governed: bool,
            *, terminal: bool = True) -> None:
    from ..ui import session_header

    meta = [
        f"aprovação: {limits.approval_mode}",
        "governança ativa" if governed else "governança desativada",
        f"limites: {limits.banner_pt()}",
        "Ctrl+C interrompe · custo estimado",
    ]
    if not terminal:
        meta.append("terminal desligado: não roda comandos (tools.shell_enabled)")
    console.print(session_header(
        "bauer run",
        workspace=str(ws),
        model=model,
        provider=provider,
        meta=meta,
    ))


def _print_round(n: int, budget, tool_log: list) -> None:
    from ..ui import progress_line

    from ..autonomous_budget import describe_limit, limit_or_none

    snap = budget.snapshot()
    mins, secs = divmod(int(snap.elapsed_seconds), 60)
    wall = limit_or_none(budget.max_wall_seconds)
    cost_cap = limit_or_none(snap.max_cost_usd)
    console.print(progress_line(
        n,
        tools=snap.tool_calls,
        tools_limit=limit_or_none(snap.max_tool_calls),
        elapsed=f"{mins}m{secs:02d}s/{describe_limit(None if wall is None else int(wall // 60), 'm')}",
        cost=f"~US$ {snap.cost_usd:.3f}/{'sem limite' if cost_cap is None else f'{cost_cap:.2f}'}",
    ))


def _summary(stop_reason: str, rounds: int, budget) -> None:
    from ..ui import result_card

    labels = {
        "completed": ("Tarefa concluída", "success", ""),
        "budget_exhausted": ("Orçamento esgotado", "warning", "Aumente um limite e execute novamente."),
        "kill_switch": ("Interrompido pelo kill-switch", "blocked", "Verifique o estado com: bauer runtime status"),
        "cancelled": ("Execução cancelada", "error", ""),
        "provider_error": ("Erro do provider", "error", "Execute bauer doctor para diagnosticar o ambiente."),
        "empty_response": ("Resposta vazia", "warning", "Revise o modelo ou tente novamente."),
        "max_rounds": ("Teto de rodadas atingido", "warning", "Ajuste os limites se a tarefa precisar continuar."),
        "interrupted": ("Interrompido pelo usuário", "error", ""),
        "validacao_reprovou": ("Validação reprovou o resultado", "error", "Leia o feedback acima e execute novamente."),
        "bloqueado": ("Bloqueado pela governança", "blocked", "Revise policy, aprovações ou o kill-switch."),
    }
    snap = budget.snapshot()
    title, kind, hint = labels.get(stop_reason, (stop_reason, "warning", ""))
    console.print()
    console.print(result_card(
        title,
        f"{rounds} rodadas · {snap.tool_calls} tools · ~US$ {snap.cost_usd:.3f} estimado",
        kind=kind,
        hint=hint,
    ))


# _finalize_run REMOVIDO: era o caller decidindo o desfecho do run
# (complete_run/fail_run/cancelled à mão) porque o `bauer run` entrava por
# kernel.admit(), sem custódia. Agora entra por kernel.execute() com o laço de
# rodadas como executor — quem fecha o run é o Kernel, depois dos gates.
# O executor só REPORTA o desfecho (status cancelled/failed no dict de retorno).
