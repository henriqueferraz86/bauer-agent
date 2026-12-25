"""O que o runtime faz com tools, e o aviso quando o modelo talvez não acompanhe."""

from __future__ import annotations

from typing import Any

#: As tools vão sempre pela API (``tools=``). Não existe protocolo por prompt:
#: chamada que o modelo escreve no texto é recuperada como rede de segurança
#: (``agno_models.textual_tool_calls``) ou recusada.
MODO_DE_TOOLS = "native"


def aviso_de_capacidade(info: Any) -> str:
    """Aviso quando o modelo não anuncia suporte a tools; "" se não há o que avisar."""
    if info is None:
        return ("O modelo não está no models.yaml e não foi possível auto-detectar: "
                "não dá para saber se ele aceita tools. Se não aceitar, o provider "
                "recusa a chamada (HTTP 400).")
    if getattr(info, "supports_tools", None) is False:
        return ("O modelo não declara a capability 'tools' no models.yaml: ele pode "
                "recusar a chamada (HTTP 400) ou só conversar, sem agir. Prefira um "
                "modelo com a capability.")
    return ""
