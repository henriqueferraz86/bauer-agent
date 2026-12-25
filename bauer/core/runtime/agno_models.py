"""Constrói o modelo Agno a partir da mesma conexão que o Bauer já usa por provider.

``commands._runtime._build_client`` é a fonte única de endereço, credencial,
cabeçalhos e timeout de cada provider. Aqui só traduzimos o cliente que ele
devolve para a classe de modelo do Agno, sem manter uma segunda tabela.

Regra de segurança: endereço ou credencial ausentes nunca ficam por conta do
SDK. O padrão dele é ``api.openai.com`` com ``OPENAI_API_KEY``, o que mandaria a
chave de um provider para outro.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from .adapters.base import RuntimeAdapterError

_CHAT_SUFFIX = "/chat/completions"
_SEM_CREDENCIAL = "not-provided"


def _config_for(config: Any, provider: str, model_name: str) -> Any:
    """Cópia da config com o provider/modelo do agente, sem tocar na original."""
    model_cfg = getattr(config, "model", None)
    if model_cfg is None:
        from ...config_loader import BauerConfig

        return BauerConfig.model_validate({"model": {"provider": provider, "name": model_name}})
    if hasattr(config, "model_copy"):
        novo = model_cfg.model_copy(update={"provider": provider, "name": model_name})
        return config.model_copy(update={"model": novo})
    cfg = copy.copy(config)
    cfg.model = copy.copy(model_cfg)
    cfg.model.provider, cfg.model.name = provider, model_name
    return cfg


def _native_client(config: Any, provider: str) -> Any:
    from ...commands._runtime import _build_client

    try:
        return _build_client(config)
    except SystemExit as exc:  # o caminho de CLI encerra o processo; aqui é um run
        raise RuntimeAdapterError(f"Credencial do provider '{provider}' indisponível.") from exc
    except AttributeError as exc:
        raise RuntimeAdapterError(f"Provider '{provider}' sem seção de configuração.") from exc


def ollama_context(config: Any, model_name: str) -> int | None:
    """Contexto calculado pelo doctor; sem ele o Ollama trunca o prompt em silêncio."""
    from ...runtime_state import read_state

    try:
        state = read_state() or {}
    except Exception:  # noqa: BLE001 — estado ilegível equivale a ausente
        state = {}
    mesmo_modelo = (state.get("configured_provider", "ollama") == "ollama"
                    and state.get("configured_model") == model_name)
    aplicado = (state.get("context") or {}).get("applied") if mesmo_modelo else None
    pedido = getattr(getattr(config, "model", None), "requested_context", None)
    valor = aplicado or pedido
    return int(valor) if isinstance(valor, int) and valor > 0 else None


def observe_model(model: Any) -> Any:
    """Guarda no modelo o que os eventos do Agno não trazem.

    - ``bauer_last_error``: a exceção do provider. ``RunError`` só traz o texto;
      429, 503 e 400 chegam iguais, e sem o status HTTP não há como decidir
      entre trocar de provider e desistir.
    - ``bauer_messages``: a lista viva da conversa. A última mensagem tem o custo
      da chamada, que ``ModelRequestCompleted`` omite.
    """
    original = getattr(model, "response_stream", None)
    if not callable(original):
        return model

    def response_stream(*args: Any, **kwargs: Any) -> Any:
        model.bauer_messages = kwargs.get("messages")
        try:
            yield from original(*args, **kwargs)
        except Exception as exc:
            model.bauer_last_error = exc
            raise

    model.bauer_last_error = model.bauer_messages = None
    model.response_stream = response_stream
    return model


def build_agno_model(config: Any, provider: str, model_name: str) -> Any:
    """Modelo Agno para ``provider``; erro explícito se a conexão não resolve."""
    from ...anthropic_client import AnthropicClient
    from ...ollama_client import OllamaClient
    from ...openai_client import OpenAIClient

    cfg = _config_for(config, provider, model_name)
    client = _native_client(cfg, provider)
    timeout = float(getattr(client, "timeout", 0) or 0) or None

    if isinstance(client, AnthropicClient):
        from agno.models.anthropic import Claude

        headers = {k.lower(): v for k, v in client._headers.items()}
        return Claude(
            id=model_name, api_key=headers.get("x-api-key") or _SEM_CREDENCIAL, timeout=timeout,
            default_headers={"anthropic-version": headers["anthropic-version"]},
            # Sem base_url fixo, ANTHROPIC_BASE_URL do ambiente redirecionaria a chave.
            client_params={"base_url": "https://api.anthropic.com"},
        )

    if isinstance(client, OllamaClient):
        # _build_client cai em Ollama para nome desconhecido.
        if provider != "ollama":
            raise RuntimeAdapterError(f"Provider '{provider}' desconhecido.")
        from agno.models.ollama import Ollama

        num_ctx = ollama_context(cfg, model_name)
        return Ollama(
            id=model_name, host=client.host, api_key=cfg.ollama.api_key or None, timeout=timeout,
            options={"num_ctx": num_ctx} if num_ctx else None,
            request_params={"think": bool(getattr(cfg.model, "think", None))},
        )

    if not isinstance(client, OpenAIClient):
        raise RuntimeAdapterError(f"Provider '{provider}' ainda não tem modelo Agno equivalente.")

    from agno.models.openai import OpenAIChat
    from agno.models.openai.like import OpenAILike

    url = client._chat_url().split("?", 1)[0]
    if not url.startswith(("http://", "https://")) or not url.endswith(_CHAT_SUFFIX):
        raise RuntimeAdapterError(f"Provider '{provider}' sem endereço configurado.")
    headers = dict(client._headers)
    headers.pop("Content-Type", None)
    api_key = headers.pop("Authorization", "").removeprefix("Bearer ").strip()
    kwargs: dict[str, Any] = {
        "id": model_name, "base_url": url[: -len(_CHAT_SUFFIX)],
        "api_key": api_key or _SEM_CREDENCIAL, "timeout": timeout,
    }
    if headers:
        kwargs["default_headers"] = headers
    if client._api_version:
        kwargs["default_query"] = {"api-version": client._api_version}
    extras = client._cost_request_extras()
    if extras:
        kwargs["extra_body"] = extras
    # Só a OpenAI entende o papel "developer" que o OpenAIChat usa no lugar de "system".
    oficial = url.startswith("https://api.openai.com/")
    return (OpenAIChat if oficial else OpenAILike)(**kwargs)


_NOME = {"name", "type", "function", "tool", "action", "id"}
_ARGUMENTOS = {"arguments", "parameters", "args"}


def is_textual_tool_call(content: Any) -> bool:
    """True quando a resposta inteira é uma chamada de tool escrita como texto."""
    if not isinstance(content, str):
        return False
    texto = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
    if not texto.startswith(("{", "[")):
        return False
    try:
        dados = json.loads(texto)
    except ValueError:
        return False
    itens = dados if isinstance(dados, list) else [dados]
    return bool(itens) and all(
        isinstance(item, dict) and _ARGUMENTOS & item.keys() and _NOME & item.keys()
        and item.keys() <= _NOME | _ARGUMENTOS
        for item in itens
    )


def reject_textual_tool_call(run_output: Any) -> None:
    """post_hook: modelo sem tool calling nativo termina em erro, não em sucesso falso.

    Alguns modelos locais (phi4-mini, qwen2.5-coder) escrevem a chamada no texto;
    o Agno encerraria como COMPLETED sem ter executado nada.
    """
    if getattr(run_output, "tools", None) or not is_textual_tool_call(getattr(run_output, "content", None)):
        return
    from agno.exceptions import CheckTrigger, OutputCheckError

    raise OutputCheckError(
        f"O modelo '{getattr(run_output, 'model', '')}' escreveu a chamada da ferramenta como texto e nada foi "
        "executado. Ele não usa ferramentas nativamente; escolha outro modelo para este agente.",
        check_trigger=CheckTrigger.OUTPUT_NOT_ALLOWED,
    )
