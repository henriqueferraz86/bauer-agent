"""Um turno pelo Agno para quem hoje chama ``agent.run_one_turn`` (plano 069, fase 2).

Quem chama continua dono do run: esta função não abre nem fecha ``Run``. Ela
recebe o contexto já montado e o ``ToolRouter`` do caller, então política,
workspace e eventos de tool são os mesmos do motor nativo.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .adapters.agno_adapter import AgnoRuntimeAdapter


def split_context(payload: list[dict[str, Any]]) -> tuple[str, str]:
    """(instruções, tarefa) de um contexto de turno único.

    O histórico do Agno vem da sessão dele. Um contexto com turnos anteriores
    seria achatado em silêncio, então é recusado.
    """
    instrucoes = [str(m.get("content") or "") for m in payload if m.get("role") == "system"]
    conversa = [m for m in payload if m.get("role") != "system"]
    if len(conversa) != 1 or conversa[0].get("role") != "user" or not isinstance(conversa[0].get("content"), str):
        raise ValueError("run_agno_turn aceita exatamente uma mensagem de usuário em texto.")
    return "\n\n".join(i for i in instrucoes if i), conversa[0]["content"]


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
    que não seja ``completed`` sobe como ``RuntimeError`` com o motivo.
    """
    instrucoes, tarefa = split_context(context.get_payload())
    adapter = AgnoRuntimeAdapter(
        config=config,
        adapter_config={**AgnoRuntimeAdapter._adapter_config_from(config), "workspace": str(router.workspace)},
        chatgpt_client=chatgpt_client,
        tool_router=router,
        runtime_event_bus=event_bus,
        runtime_policy_root=runtime_root,
    )
    result = adapter.run_agent({
        "run_id": run_id,
        "session_id": session_id,
        "user_id": user_id,
        "task": tarefa,
        "agent_id": agent_id,
        "agent_spec": {
            "id": agent_id,
            "name": "Bauer",
            "provider": str(config.model.provider),
            "model": model or str(config.model.name),
            "instructions": instrucoes,
            "tools": router.available_tools(),
            "session_id": session_id,
            "user_id": user_id,
        },
    })
    erro = str(result.get("error") or "")
    if result.get("status") == "cancelled":
        from ...provider_retry import ProviderRetryInterrupted

        if "kill_switch" in erro:
            raise ProviderRetryInterrupted("kill_switch")
        raise ProviderRetryInterrupted("budget_exhausted" if "budget_exhausted" in erro else "cancelled")
    if result.get("status") != "completed":
        raise RuntimeError(erro or "Agno não concluiu o turno")
    tools = (result.get("metadata") or {}).get("tools") or []
    return str(result.get("output") or ""), [
        {"tool": str(item.get("tool_name") or "agno.tool"),
         "result": str(item.get("result") or item.get("status") or "completed")}
        for item in tools if isinstance(item, dict)
    ]
