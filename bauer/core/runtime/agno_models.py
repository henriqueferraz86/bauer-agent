"""Constrói o modelo Agno a partir da mesma conexão que o Bauer já usa por provider.

``commands._runtime._build_client`` é a fonte única de endereço, credencial,
cabeçalhos e timeout de cada provider. Aqui só traduzimos o cliente que ele
devolve para a classe de modelo do Agno, sem manter uma segunda tabela.

Regra de segurança: endereço ou credencial ausentes nunca ficam por conta do
SDK. O padrão dele é ``api.openai.com`` com ``OPENAI_API_KEY``, o que mandaria a
chave de um provider para outro.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import json
import queue
import re
import threading
import time
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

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


def observe_model(model: Any, on_failed_call: Any = None, on_call: Any = None) -> Any:
    """Guarda no modelo o que os eventos do Agno não trazem.

    - ``bauer_last_error``: a exceção do provider. ``RunError`` só traz o texto;
      429, 503 e 400 chegam iguais, e sem o status HTTP não há como decidir
      entre trocar de provider e desistir.
    - ``on_failed_call``: chamado a cada chamada ao provider que falhou; ela não
      vira evento nem tem uso informado.
    - ``on_call``: recebe as métricas de cada chamada concluída, com o custo, que
      os eventos do Agno omitem, e com o modelo de quem a fez.
    """
    original = getattr(model, "response_stream", None)
    if not callable(original):
        return model

    def response_stream(*args: Any, **kwargs: Any) -> Any:
        try:
            yield from original(*args, **kwargs)
        except Exception as exc:
            model.bauer_last_error = exc
            raise

    model.bauer_last_error = None
    model.response_stream = response_stream
    model.bauer_reports_calls = False
    _retry_transient_calls(model, on_failed_call, on_call)
    _recover_textual_calls(model)
    return model


def _wait_provider(exc: Exception, attempt: int) -> bool:
    """Falha passageira: espera e devolve True para repetir a mesma chamada.

    A espera obedece ao ``ExecutionControl``: cancelar, kill-switch e orçamento
    sobem como ``ProviderRetryInterrupted``, sem outra chamada ao provider.
    """
    from ... import provider_retry
    from ...delta_stream import emit_provider_retry, emit_round_start
    from ...execution_control import current_control

    if attempt > provider_retry.MAX_CONSECUTIVE_RETRIES or not provider_retry.is_transient_failure(exc):
        return False
    control = current_control()
    stop = control.check if control is not None else None
    provider_retry.check_provider_retry_interrupt(interrupt_check=stop)
    delay = provider_retry.retry_delay_s(attempt)
    emit_provider_retry(attempt, delay)
    provider_retry.wait_provider_retry(delay, interrupt_check=stop)
    emit_round_start()
    return True


#: Há provedor que mantém a conexão aberta sem responder, e aí o tempo limite de rede nunca vence.
#: A folga é para modelo que raciocina, ou escreve um arquivo longo, sem emitir nada no caminho.
MODEL_SILENCE_S = 600.0
_POLL_S = 1.0


def _watched(events: Iterator[Any], silence_s: float | None) -> Iterator[Any]:
    """Lê a resposta em outra thread, para parada e limites valerem com o modelo mudo.

    Um pedaço por vez: nada é lido antes de quem consome pedir. Se a leitura for
    abandonada, a thread fica presa só até a conexão cair e não executa mais nada.
    """
    from ...execution_control import checkpoint_execution, current_control

    if current_control() is None:
        yield from events
        return
    asked: queue.SimpleQueue[bool] = queue.SimpleQueue()
    answers: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()

    def read() -> None:
        while asked.get():
            try:
                answers.put(("item", next(events)))
            except StopIteration:
                return answers.put(("end", None))
            except BaseException as exc:  # noqa: BLE001 - quem consome é que decide
                return answers.put(("error", exc))
        close = getattr(events, "close", None)
        if close is not None:
            with contextlib.suppress(Exception):
                close()

    threading.Thread(target=contextvars.copy_context().run, args=(read,), name="bauer-model-read", daemon=True).start()
    try:
        while True:
            asked.put(True)
            since = time.monotonic()
            while True:
                try:
                    kind, value = answers.get(timeout=_POLL_S)
                    break
                except queue.Empty:
                    checkpoint_execution()
                    if silence_s is not None and time.monotonic() - since > silence_s:
                        raise TimeoutError(f"Request timed out: o modelo ficou {silence_s:.0f} s sem responder.") from None
            if kind == "end":
                return
            if kind == "error":
                raise value
            yield value
    finally:
        asked.put(False)


def _retry_transient_calls(model: Any, on_failed_call: Any, on_call: Any = None) -> None:
    """Repete a CHAMADA ao provider, nunca o turno: nenhuma ação roda de novo.

    Só repete enquanto nada da resposta saiu; depois disso repetir duplicaria o
    texto já mostrado.
    """
    from agno.exceptions import RunCancelledException

    from ...provider_retry import ProviderRetryInterrupted

    interrupted = (ProviderRetryInterrupted, RunCancelledException)
    # Modelo local em máquina lenta pode demorar mais que isso para a primeira palavra.
    local = type(model).__name__ == "Ollama"

    def failed() -> None:
        if on_failed_call is not None:
            on_failed_call()

    def done(kwargs: dict[str, Any]) -> None:
        if on_call is not None:
            model.bauer_reports_calls = True
            on_call(getattr(kwargs.get("assistant_message"), "metrics", None))

    def abandoned(kwargs: dict[str, Any]) -> None:
        """Parada no meio do fluxo: conta o uso, se o provider já o informou."""
        metrics = getattr(kwargs.get("stream_data"), "response_metrics", None)
        if on_call is not None and getattr(metrics, "total_tokens", None):
            model.bauer_reports_calls = True
            on_call(metrics)

    def visible(delta: Any) -> bool:
        return any(getattr(delta, field, None) for field in ("content", "tool_calls", "reasoning_content"))

    def stream(original: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            attempt, started = 0, False
            while True:
                try:
                    for delta in _watched(iter(original(*args, **kwargs)), None if local else MODEL_SILENCE_S):
                        started = started or visible(delta)
                        yield delta
                    done(kwargs)
                    return
                except GeneratorExit:
                    abandoned(kwargs)
                    raise
                except interrupted:
                    raise
                except Exception as exc:
                    failed()
                    attempt += 1
                    if started or not _wait_provider(exc, attempt):
                        raise
        return wrapped

    def astream(original: Any) -> Any:
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            attempt, started = 0, False
            while True:
                try:
                    async for delta in original(*args, **kwargs):
                        started = started or visible(delta)
                        yield delta
                    done(kwargs)
                    return
                except GeneratorExit:
                    abandoned(kwargs)
                    raise
                except interrupted:
                    raise
                except Exception as exc:
                    failed()
                    attempt += 1
                    # Em thread: a espera não pode parar o servidor inteiro.
                    if started or not await asyncio.to_thread(_wait_provider, exc, attempt):
                        raise
        return wrapped

    def call(original: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            attempt = 0
            while True:
                try:
                    result = original(*args, **kwargs)
                    done(kwargs)
                    return result
                except interrupted:
                    raise
                except Exception as exc:
                    failed()
                    attempt += 1
                    if not _wait_provider(exc, attempt):
                        raise
        return wrapped

    def acall(original: Any) -> Any:
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            attempt = 0
            while True:
                try:
                    result = await original(*args, **kwargs)
                    done(kwargs)
                    return result
                except interrupted:
                    raise
                except Exception as exc:
                    failed()
                    attempt += 1
                    if not await asyncio.to_thread(_wait_provider, exc, attempt):
                        raise
        return wrapped

    _wrap_calls(model, stream, astream, call, acall)


def _wrap_calls(model: Any, stream: Any, astream: Any, call: Any, acall: Any) -> None:
    """Envolve os quatro pontos em que o Agno fala com o provider."""
    for name, wrap in (("process_response_stream", stream), ("aprocess_response_stream", astream),
                       ("_process_model_response", call), ("_aprocess_model_response", acall)):
        original = getattr(model, name, None)
        if callable(original):
            setattr(model, name, wrap(original))


def _recover_textual_calls(model: Any) -> None:
    """Chamada de tool escrita no texto vira chamada de verdade, como no motor nativo.

    Acontece logo depois da resposta do provider e antes de o Agno decidir se há
    tools a executar. A execução segue pelo mesmo ToolRouter e pelos mesmos hooks.
    """
    def fix(kwargs: dict[str, Any]) -> None:
        message = kwargs.get("assistant_message")
        if message is None or message.tool_calls:
            return
        available = {str((item.get("function") or {}).get("name"))
                     for item in kwargs.get("tools") or [] if isinstance(item, dict)}
        calls = textual_tool_calls(message.content, available)
        if calls:
            message.tool_calls, message.content = calls, None

    def stream(original: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            yield from original(*args, **kwargs)
            fix(kwargs)
        return wrapped

    def astream(original: Any) -> Any:
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            async for item in original(*args, **kwargs):
                yield item
            fix(kwargs)
        return wrapped

    def call(original: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            fix(kwargs)
            return result
        return wrapped

    def acall(original: Any) -> Any:
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            result = await original(*args, **kwargs)
            fix(kwargs)
            return result
        return wrapped

    _wrap_calls(model, stream, astream, call, acall)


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


#: Marcador do deepseek que às vezes vaza para o texto da resposta.
_DEEPSEEK_CALL = re.compile(r"<｜tool▁sep｜>\s*([\w.-]+)\s*(?:```)?\s*(?:json)?\s*")


def textual_tool_calls(content: Any, available: set[str]) -> list[dict[str, Any]]:
    """Chamadas escritas como texto, no formato estruturado; vazio se não houver.

    Só vale quando a resposta inteira é a chamada, ou com o marcador do deepseek:
    um JSON de exemplo no meio de uma explicação não pode ser executado.
    """
    if not isinstance(content, str):
        return []
    achadas: list[tuple[Any, Any]] = []
    if "<｜tool▁sep｜>" in content:
        for marca in _DEEPSEEK_CALL.finditer(content):
            try:
                achadas.append((marca.group(1), json.JSONDecoder().raw_decode(content, marca.end())[0]))
            except ValueError:
                return []
    elif is_textual_tool_call(content):
        dados = json.loads(_sem_cerca(content))
        for item in dados if isinstance(dados, list) else [dados]:
            alvo = item["function"] if isinstance(item.get("function"), dict) else item
            nome = next((alvo[k] for k in ("name", "tool", "action", "function") if isinstance(alvo.get(k), str)), None)
            args: Any = next((alvo[k] for k in ("arguments", "parameters", "args") if k in alvo), None)
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    return []
            achadas.append((nome, args))
    if not all(nome in available and isinstance(args, dict) for nome, args in achadas):
        return []
    return [{"id": f"text_call_{uuid4().hex[:12]}", "type": "function",
             "function": {"name": nome, "arguments": json.dumps(args, ensure_ascii=False)}}
            for nome, args in achadas]


def _sem_cerca(texto: str) -> str:
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", texto.strip())


def is_textual_tool_call(content: Any) -> bool:
    """True quando a resposta inteira é uma chamada de tool escrita como texto."""
    if not isinstance(content, str):
        return False
    if "<｜tool▁sep｜>" in content:
        return True
    texto = _sem_cerca(content)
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
