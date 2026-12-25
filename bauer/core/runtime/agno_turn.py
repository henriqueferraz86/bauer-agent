"""Turnos pelo Agno para quem hoje chama ``agent.run_one_turn`` (plano 069, fase 2).

Quem chama continua dono do run: nada aqui abre nem fecha ``Run``. O contexto e
o ``ToolRouter`` são os do caller, então política, workspace e eventos de tool
são os mesmos do motor nativo.

- ``run_agno_turn``: um turno, contexto com uma única mensagem de usuário.
- ``run_agno_round``: uma rodada de laço. O ``ContextManager`` do Bauer é o dono
  do histórico; ele vai inteiro ao modelo e recebe de volta o que aconteceu.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from .adapters.agno_adapter import AgnoRuntimeAdapter


class AgnoTurnError(RuntimeError):
    """Turno que não concluiu. ``status_code`` é o HTTP do provider, se houver."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def split_context(payload: list[dict[str, Any]]) -> tuple[str, str]:
    """(instruções, tarefa) de um contexto de turno único.

    Um contexto com turnos anteriores seria achatado em silêncio, então é
    recusado: para isso existe ``run_agno_round``.
    """
    instrucoes, conversa = _separa(payload)
    if len(conversa) != 1 or conversa[0].get("role") != "user" or not isinstance(conversa[0].get("content"), str):
        raise ValueError("run_agno_turn aceita exatamente uma mensagem de usuário em texto.")
    return instrucoes, conversa[0]["content"]


def _separa(payload: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    instrucoes = [str(m.get("content") or "") for m in payload if m.get("role") == "system"]
    return "\n\n".join(i for i in instrucoes if i), [m for m in payload if m.get("role") != "system"]


def _executa(
    config: Any, router: Any, *, provider: str, model: str, instrucoes: str,
    run_id: str, session_id: str, agent_id: str, user_id: str,
    runtime_root: str | Path | None, event_bus: Any | None, chatgpt_client: Any | None,
    entrada: dict[str, Any], spec_extra: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """(resposta, tools cruas). Falha leva as tools já executadas em ``agno_tools``."""
    adapter = AgnoRuntimeAdapter(
        config=config,
        adapter_config={**AgnoRuntimeAdapter._adapter_config_from(config), "workspace": str(router.workspace)},
        chatgpt_client=chatgpt_client,
        tool_router=router,
        runtime_event_bus=event_bus,
        runtime_policy_root=runtime_root,
        event_sink=_mostra_atividade,
    )
    result = adapter.run_agent({
        "run_id": run_id,
        "session_id": session_id,
        "user_id": user_id,
        "agent_id": agent_id,
        **entrada,
        "agent_spec": {
            "id": agent_id,
            "name": "Bauer",
            "provider": provider,
            "model": model,
            "instructions": instrucoes,
            "tools": router.available_tools(),
            "session_id": session_id,
            "user_id": user_id,
            **(spec_extra or {}),
        },
    })
    tools = [t for t in (result.get("metadata") or {}).get("tools") or [] if isinstance(t, dict)]
    if result.get("status") == "completed":
        # Como no motor nativo: a resposta é o texto da última chamada, sem a
        # narração entre ferramentas.
        return str(result.get("final_text") or result.get("output") or ""), tools

    erro = str(result.get("error") or "")
    exc: Exception
    if result.get("status") == "cancelled":
        from ...provider_retry import ProviderRetryInterrupted

        if "kill_switch" in erro:
            exc = ProviderRetryInterrupted("kill_switch")
        else:
            exc = ProviderRetryInterrupted("budget_exhausted" if "budget_exhausted" in erro else "cancelled")
    else:
        exc = AgnoTurnError(erro or "Agno não concluiu o turno", status_code=result.get("status_code"))
    exc.__dict__["agno_tools"] = tools
    raise exc


def _mostra_atividade(evento: dict[str, Any]) -> None:
    """Leva ao sink ao vivo a ferramenta em uso; o texto o adaptador já leva."""
    from ...delta_stream import emit_round_start, emit_tool

    tipo = evento.get("event")
    if tipo == "tool.call.requested":
        emit_tool(str((evento.get("data") or {}).get("tool_name") or evento.get("tool_name") or ""))
    elif tipo in {"tool.call.completed", "tool.call.failed"}:
        emit_round_start()


def _espera_provider(exc: Exception, tentativa: int) -> bool:
    """Falha passageira: espera e devolve True para repetir. Como no motor nativo.

    A espera obedece ao ``ExecutionControl``: cancelar, kill-switch e orçamento
    sobem como ``ProviderRetryInterrupted`` sem outra chamada ao provider.
    """
    from ... import provider_retry
    from ...delta_stream import emit_provider_retry, emit_round_start
    from ...execution_control import current_control

    if tentativa > provider_retry.MAX_CONSECUTIVE_RETRIES or not provider_retry.is_transient_failure(exc):
        return False
    controle = current_control()
    parar = controle.check if controle is not None else None
    provider_retry.check_provider_retry_interrupt(interrupt_check=parar)
    espera = provider_retry.retry_delay_s(tentativa)
    emit_provider_retry(tentativa, espera)
    provider_retry.wait_provider_retry(espera, interrupt_check=parar)
    emit_round_start()
    return True


def loop_control(workspace: str | Path, should_stop: Any, budget: Any) -> Any:
    """Controle que aplica os limites do laço também DENTRO da rodada."""
    from ...autonomous_budget import limit_or_none
    from ...execution_control import ExecutionControl

    controle = ExecutionControl(workspace=Path(workspace), check_callback=should_stop)
    # Uma tool que estoura o próprio tempo vira erro para o modelo, não fim do laço.
    controle.tool_timeout_cancels = False
    controle.max_tool_calls = limit_or_none(budget.max_tool_calls)
    return controle


def _tool_log(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"tool": str(t.get("tool_name") or "agno.tool"),
             "result": str(t.get("result") or t.get("status") or "completed")} for t in tools]


def run_agno_turn(
    config: Any,
    router: Any,
    context: Any,
    *,
    run_id: str,
    session_id: str,
    agent_id: str,
    user_id: str,
    runtime_root: str | Path | None = None,
    event_bus: Any | None = None,
    chatgpt_client: Any | None = None,
    model: str = "",
) -> tuple[str, list[dict[str, Any]]]:
    """Executa o turno e devolve ``(resposta, tool_log)``, como ``run_one_turn``.

    Cancelamento sobe como ``ProviderRetryInterrupted`` e qualquer outro fim
    que não seja ``completed`` sobe como ``AgnoTurnError`` com o motivo.
    """
    instrucoes, tarefa = split_context(context.get_payload())
    tentativa = 0
    while True:
        try:
            texto, tools = _executa(
                config, router, provider=str(config.model.provider), model=model or str(config.model.name),
                instrucoes=instrucoes, run_id=run_id, session_id=session_id, agent_id=agent_id, user_id=user_id,
                runtime_root=runtime_root, event_bus=event_bus, chatgpt_client=chatgpt_client,
                entrada={"task": tarefa},
            )
            return texto, _tool_log(tools)
        except AgnoTurnError as exc:
            tentativa += 1
            # Com ações já feitas, repetir a tarefa do zero as executaria de novo.
            if getattr(exc, "agno_tools", None) or not _espera_provider(exc, tentativa):
                raise


def fallback_targets(config: Any, primary: tuple[str, str]) -> list[tuple[str, str]]:
    """(provider, modelo) de ``model.fallback_models``, sem repetir o principal."""
    alvos: list[tuple[str, str]] = []
    for item in getattr(config.model, "fallback_models", None) or []:
        ler = item.get if isinstance(item, dict) else lambda campo, item=item: getattr(item, campo, "")
        alvo = (str(ler("provider") or ""), str(ler("name") or ""))
        if all(alvo) and alvo != primary and alvo not in alvos:
            alvos.append(alvo)
    return alvos


def _registra_no_contexto(context: Any, tools: list[dict[str, Any]], texto: str) -> None:
    """Devolve ao histórico do Bauer o que o turno executou e respondeu.

    Vale também para turno que falhou: a próxima tentativa precisa saber quais
    ações já aconteceram, para não repeti-las.
    """
    from ...agent import _ctx_result_for_context

    for tool in tools:
        nome = str(tool.get("tool_name") or "agno.tool")
        call_id = str(tool.get("tool_call_id") or f"call_{uuid4().hex}")
        resultado, _ = _ctx_result_for_context(nome, str(tool.get("result") or tool.get("status") or ""))
        context.messages.append({"role": "assistant", "content": "", "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": nome, "arguments": json.dumps(tool.get("tool_args") or {}, ensure_ascii=False)},
        }]})
        context.messages.append({"role": "tool", "tool_call_id": call_id, "tool_name": nome, "content": resultado})
    if texto.strip():
        context.add_assistant(texto)


def run_agno_round(
    config: Any,
    router: Any,
    context: Any,
    *,
    provider: str,
    model: str,
    fallbacks: list[tuple[str, str]],
    run_id: str,
    agent_id: str,
    user_id: str,
    runtime_root: str | Path | None = None,
    event_bus: Any | None = None,
    chatgpt_client: Any | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Uma rodada de laço, com o contrato de ``run_one_turn_with_fallback``.

    Limites de tempo, tools e kill-switch dentro da rodada vêm do
    ``ExecutionControl`` ativo. A exceção sobe com ``partial_tool_log``.
    """
    from ...agent import MAX_TOOL_TURNS
    from ...error_classifier import classify_api_error

    alvos = [(provider, model), *fallbacks]
    feitas: list[dict[str, Any]] = []
    indice, recuperou_vazia, tentativa = 0, False, 0
    while True:
        provider, model = alvos[indice]
        instrucoes, conversa = _separa(context.get_payload())
        try:
            texto, tools = _executa(
                config, router, provider=provider, model=model, instrucoes=instrucoes,
                run_id=run_id, session_id=f"{run_id}-loop", agent_id=agent_id, user_id=user_id,
                runtime_root=runtime_root, event_bus=event_bus,
                # O cliente vivo é o do provider principal.
                chatgpt_client=chatgpt_client if indice == 0 else None,
                entrada={"history": conversa},
                spec_extra={"stateless": True, "tool_call_limit": MAX_TOOL_TURNS},
            )
        except Exception as exc:
            parciais = getattr(exc, "agno_tools", [])
            _registra_no_contexto(context, parciais, "")
            feitas.extend(parciais)
            if isinstance(exc, AgnoTurnError):
                # O contexto já tem o que foi feito: repetir continua daí.
                tentativa = 1 if parciais else tentativa + 1
                try:
                    if _espera_provider(exc, tentativa):
                        continue
                except Exception as parou:
                    parou.partial_tool_log = _tool_log(feitas)  # type: ignore[attr-defined]
                    raise
            if (isinstance(exc, AgnoTurnError) and indice < len(alvos) - 1
                    and classify_api_error(exc).should_fallback):
                indice, tentativa = indice + 1, 0
                logging.getLogger("bauer.agno_turn").info(
                    "provider %s falhou; fallback %d/%d", provider, indice, len(alvos) - 1)
                continue
            exc.partial_tool_log = _tool_log(feitas)  # type: ignore[attr-defined]
            raise
        _registra_no_contexto(context, tools, texto)
        feitas.extend(tools)
        if not texto.strip() and not feitas and not recuperou_vazia:
            # Contexto sobrecarregado é a causa comum de resposta vazia.
            recuperou_vazia = True
            context.force_compress()
            continue
        return texto, _tool_log(feitas)
