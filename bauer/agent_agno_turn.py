"""Turno do chat interativo e do ``/loop`` da CLI pelo Agno.

Mesmo contrato de ``agent._run_tool_loop_body``: quem chama não sabe qual motor
rodou. O histórico, as ferramentas e o modelo são os da sessão.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from .execution_control import ExecutionControl
from .provider_retry import ProviderRetryInterrupted


class _Custo:
    """Soma uso e custo de cada chamada ao modelo, repassando ao sink externo."""

    def __init__(self, budget: Any, externo: Any) -> None:
        self.budget, self.externo = budget, externo
        self.usage: dict[str, int] = {}
        self.usd, self.chamadas, self.conhecido = 0.0, 0, True

    def __call__(self, provider: str, model: str, usage: dict, cost_usd: float) -> None:
        from .account_usage import merge_usage, normalize_usage
        from .usage_pricing import provider_e_local

        self.chamadas += 1
        self.usd += cost_usd
        self.conhecido = self.conhecido and bool(usage or cost_usd or provider_e_local(provider))
        self.usage = merge_usage(self.usage, normalize_usage(usage))
        if self.budget is not None and not self.budget.is_exhausted:
            self.budget.consume_llm_call(cost_usd)
        if self.externo is not None:
            self.externo(provider, model, usage, cost_usd)


def _provider_do_cliente(client: Any, config: Any = None) -> str:
    from .ollama_client import OllamaClient

    provider = getattr(client, "_provider", None)
    if isinstance(provider, str) and provider:
        return provider
    return "ollama" if config is None or isinstance(client, OllamaClient) else str(config.model.provider)


def run_agno_cli_turn(
    *, ctx: Any, router: Any, state: Any, console: Any, fallback_clients: Any, stats: Any,
    session_store: Any, session_id: str | None, active_workspace: Any, turn_input_text: str,
    memprov: Any, budget: Any = None, guardrail: Any = None, streamer: Any = None,
) -> Any:
    from rich.markup import escape

    from .agent import _CTX_WARN_THRESHOLD, _fecha_turno, _linha_de_custo, _TurnOutcome
    from .config_loader import config_do_turno
    from .core.runtime.agno_repetition import LOOP_STOPPED, parada_por_repeticao
    from .core.runtime.agno_turn import run_agno_round
    from .cost_meter import cost_sink
    from .delta_stream import reset_sink, set_sink

    cfg = config_do_turno(state.config_path, _provider_do_cliente(state.client), state.active_model)
    if ctx.usage_pct >= _CTX_WARN_THRESHOLD:
        console.print(f"[yellow]⚠ Contexto em {int(ctx.usage_pct * 100)}% do budget "
                      f"({ctx.used_tokens}/{ctx.budget} tokens). "
                      "Use [bold]/clear[/bold] se o modelo ficar lento.[/yellow]")
    if memprov is not None:
        try:
            memprov.on_turn_start(state.mem_turn_idx, ctx.messages)
        except Exception:  # noqa: BLE001 — memória é auxílio
            pass

    reservas = [fb if isinstance(fb, (list, tuple)) else (fb, state.active_model)
                for fb in (fallback_clients or [])[state.fb_idx:]]
    feitas: list[dict] = []
    parada: list[str] = []
    ja_usadas = budget.snapshot().tool_calls if budget is not None else 0

    def deve_parar() -> str | None:
        if parada:
            return "cancelled"
        if streamer is not None and getattr(streamer, "cancelled", False):
            return "cancelled"
        return "budget_exhausted" if budget is not None and budget.is_exhausted else None

    def ferramenta(tool: dict) -> None:
        nome, resultado = str(tool.get("tool_name") or "?"), str(tool.get("result") or "")
        falhou = tool.get("status") == "failed" or resultado.startswith("[Erro:")
        feitas.append({"tool": nome, "result": resultado[:300]})
        # Resultado reaproveitado não rodou: "0ms" mentiria.
        elapsed = None if resultado.startswith("[dedup]") else tool.get("elapsed_ms")
        _mostra_ferramenta(console, nome, resultado, falhou, elapsed)
        if budget is not None and not budget.is_exhausted:
            budget.consume_tool_call()
        if guardrail is not None:
            decisao = guardrail.after_call(nome, tool.get("tool_args") or {}, resultado, failed=falhou)
            # O teto somado de falhas só aparece ao perguntar pela próxima chamada.
            proxima = guardrail.before_call(nome, tool.get("tool_args") or {})
            decisao = proxima if proxima.action == "halt" else decisao
            if decisao.should_halt:
                parada.append(decisao.message)

    def trocou(posicao: int, erro: Exception) -> None:
        client, model = reservas[posicao - 1][:2]
        state.fb_idx += 1
        state.client, state.active_model = client, model
        stats.model = model
        stats.provider = ctx._provider = _provider_do_cliente(client, cfg)
        console.print(f"[yellow]⚡ Provider falhou — trocando para fallback "
                      f"{state.fb_idx}/{len(fallback_clients)}: [bold]{model}[/bold][/yellow]")

    controle = ExecutionControl(workspace=active_workspace, check_callback=deve_parar)
    # Ferramenta que estoura o próprio tempo vira erro para o modelo, não fim do turno.
    controle.tool_timeout_cancels = False
    if budget is not None:
        from .autonomous_budget import limit_or_none

        teto = limit_or_none(budget.max_tool_calls)
        controle.max_tool_calls = None if teto is None else max(0, teto - ja_usadas)

    custo = _Custo(budget, cost_sink.get())
    token_custo = cost_sink.set(custo)
    token_tela = set_sink(streamer) if streamer is not None else None
    kernel = state.kernel
    texto = ""
    erro: Exception | None = None
    try:
        with controle.activate():
            texto, _ = run_agno_round(
                cfg, router, ctx, provider=_provider_do_cliente(state.client, cfg), model=state.active_model,
                fallbacks=[(_provider_do_cliente(fb[0], cfg), fb[1]) for fb in reservas],
                run_id=state.run_id or f"cli-{uuid4()}", session_id=session_id or "",
                agent_id="cli.agent", user_id="cli",
                runtime_root=getattr(getattr(getattr(kernel, "runs", None), "store", None), "root", None),
                event_bus=getattr(kernel, "bus", None), chatgpt_client=state.client,
                adapter_extra={"tool_sink": ferramenta}, on_fallback=trocou,
                on_compress=lambda: console.print(
                    "[yellow]⚠ O histórico não coube na janela do modelo: contexto comprimido.[/yellow]"),
            )
    except KeyboardInterrupt:
        erro = ProviderRetryInterrupted("cancelled")
    except Exception as exc:  # noqa: BLE001 — vira desfecho do turno, não fim da sessão
        erro = exc
    finally:
        if token_tela is not None:
            reset_sink(token_tela)
        cost_sink.reset(token_custo)
        controle.close()

    stats.record_measured_usage(custo.usage, custo.usd)
    metrics = {"cost_estimate": round(custo.usd, 6), "llm_calls_count": custo.chamadas,
               "usage_known": bool(custo.chamadas) and custo.conhecido}
    if erro is None and texto.strip():
        _fecha_turno(
            ctx=ctx, router=router, state=state, stats=stats, session_store=session_store,
            session_id=session_id, active_workspace=active_workspace, turn_input_text=turn_input_text,
            memprov=memprov, streamer=streamer, display=texto, tool_log=feitas,
        )
        motivo = parada_por_repeticao(texto)
        if motivo:
            console.print(f"[yellow]{escape(motivo)}[/yellow]")
            return _TurnOutcome(kind="loop_hard_stop" if motivo == LOOP_STOPPED else "guardrail_halt",
                                display=motivo, tool_log=feitas, metrics=metrics)
        linha = _linha_de_custo(custo.usage, stats.cost_usd_total) if custo.usage.get("total_tokens") else ""
        return _TurnOutcome(kind="final", display=texto, tool_log=feitas, turn_cost_line=linha, metrics=metrics)

    kind, display = _desfecho(erro, parada, console, stats, len(fallback_clients or []), state.fb_idx)
    if ctx.messages and ctx.messages[-1]["role"] == "user":
        ctx.messages.pop()
    return _TurnOutcome(kind=kind, display=display, tool_log=feitas, metrics=metrics)


def _desfecho(erro: Exception | None, parada: list[str], console: Any, stats: Any,
              reservas: int, usadas: int) -> tuple[Any, str]:
    """Nome e texto do fim sem resposta, já avisado na tela."""
    from rich.markup import escape

    if erro is None:
        aviso = "O modelo não respondeu, mesmo com o contexto comprimido. Tente de novo ou troque com /model."
        console.print(f"[yellow]{aviso}[/yellow]")
        return "empty_response", aviso
    if parada:
        console.print(f"[yellow]{escape(parada[0])}[/yellow]")
        return "guardrail_halt", parada[0]
    if isinstance(erro, ProviderRetryInterrupted):
        if erro.reason == "budget_exhausted":
            return "budget_exhausted", ""
        if erro.reason == "kill_switch":
            console.print("[yellow]Turno interrompido: kill-switch ativo.[/yellow]")
            return "interrupted", ""
        console.print("\n[dim]\\[interrompido][/dim]")
        return "interrupted", ""
    console.print(f"\n[red]Erro do provider:[/red] {escape(str(erro))}")
    if reservas and usadas >= reservas:
        console.print(f"[dim]Todos os {reservas} fallbacks foram tentados.[/dim]")
    stats.record_error(str(erro))
    return "provider_error", str(erro)


def _mostra_ferramenta(console: Any, nome: str, resultado: str, falhou: bool, elapsed_ms: int | None) -> None:
    from .agent import _format_tool_display
    from .ui import tool_block

    console.print(tool_block(nome, _format_tool_display(nome, resultado), status="fail" if falhou else "ok",
                             elapsed_ms=elapsed_ms, result=resultado))
