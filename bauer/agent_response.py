"""Coleta, recuperação e fallback de respostas de provedores LLM."""

from __future__ import annotations

import json
import time
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Callable, Iterator


if TYPE_CHECKING:
    from .ollama_client import OllamaClient


_ACCOUNTED_CALLS: ContextVar[dict[tuple[int, str], int] | None] = ContextVar(
    "bauer_bridge_accounted_calls", default=None,
)
_log = logging.getLogger("bauer.agent_response")


@contextmanager
def account_provider_call(client: Any, model_name: str) -> Iterator[None]:
    """Report one call's current usage, including failure, unless a nested call did.

    The counter belongs to this execution context. A custom collector may wrap
    the standard retry collector; its outer boundary must not charge the last
    retry again. Usage reset/reporting remain best-effort auxiliary operations.
    """
    # Keep counters only for this collection stack, keyed by the provider call.
    # Immutable updates isolate copied contexts; other clients/models nested in
    # a custom provider still report their independent usage.
    token = _ACCOUNTED_CALLS.set({}) if _ACCOUNTED_CALLS.get() is None else None
    try:
        key = (id(client), model_name)
        before = (_ACCOUNTED_CALLS.get() or {}).get(key, 0)
        previous_usage = None
        cleared = False
        try:
            previous_usage = getattr(client, "last_usage", None)
            if isinstance(previous_usage, dict):
                previous_usage = previous_usage.copy()
            client.last_usage = None
            cleared = True
        except Exception:  # noqa: BLE001 -- telemetry cannot prevent a provider call
            _log.debug("Provider usage reset unavailable", exc_info=True)
        try:
            yield
        finally:
            if (_ACCOUNTED_CALLS.get() or {}).get(key, 0) == before:
                try:
                    from .cost_meter import provider_from_client, report_llm_cost

                    usage = getattr(client, "last_usage", None)
                    if not cleared and usage == previous_usage:
                        usage = None
                    report_llm_cost(provider_from_client(client), model_name, usage)
                except Exception:  # noqa: BLE001 -- preserve provider failure/result
                    _log.debug("Provider usage reporting failed", exc_info=True)
                finally:
                    _ACCOUNTED_CALLS.set({**(_ACCOUNTED_CALLS.get() or {}), key: before + 1})
    finally:
        if token is not None:
            _ACCOUNTED_CALLS.reset(token)


def stream_to_sink(
    client: "OllamaClient", model_name: str, api_payload: list[dict], *,
    max_retries: int = 2, on_retry=None,
) -> list[str]:
    """Consome o stream com retry somente antes da emissão do primeiro token."""
    from .delta_stream import emit_delta, emit_round_start, get_sink
    from .error_classifier import classify_api_error
    from .retry_utils import jittered_backoff
    from .execution_control import ExecutionControlError, checkpoint_execution, controlled_sleep, current_control

    parts: list[str] = []
    for attempt in range(max_retries + 1):
        checkpoint_execution()
        emit_round_start()
        parts = []
        try:
            with account_provider_call(client, model_name):
                for chunk in client.chat_stream(model_name, api_payload):
                    checkpoint_execution()
                    sink = get_sink()
                    if sink is not None and getattr(sink, "cancelled", False):
                        from .voice_session import VoiceTurnCancelled

                        raise VoiceTurnCancelled("turno de voz interrompido")
                    parts.append(chunk)
                    emit_delta(chunk)
                    if getattr(sink, "cancelled", False):
                        from .voice_session import VoiceTurnCancelled

                        raise VoiceTurnCancelled("turno de voz interrompido")
            checkpoint_execution()
            return parts
        except Exception as exc:  # noqa: BLE001 - classificado a seguir
            from .voice_session import VoiceTurnCancelled
            from .provider_retry import ProviderRetryInterrupted

            if parts or isinstance(exc, (VoiceTurnCancelled, ProviderRetryInterrupted, ExecutionControlError)):
                raise
            classified = classify_api_error(exc)
            if not classified.retryable or attempt >= max_retries:
                raise
            wait = jittered_backoff(attempt, base_delay=5.0, max_delay=60.0)
            if on_retry is not None:
                try:
                    on_retry(attempt + 1, classified, wait)
                except Exception as callback_exc:  # noqa: BLE001
                    from .logging_config import log_suppressed

                    log_suppressed("stream.on_retry", callback_exc)
            if current_control() is not None:
                controlled_sleep(wait)
            else:
                time.sleep(wait)
    return parts


def collect_response(
    client: "OllamaClient", model_name: str, payload: list[dict], *,
    stream_to_sink_fn: Callable[..., list[str]] = stream_to_sink,
) -> str:
    """Coleta uma resposta completa, com hooks, cache, custo e sanitização."""
    from .execution_control import checkpoint_execution, current_control
    checkpoint_execution()
    try:
        from .plugin_hooks import hooks

        hooks.ensure_plugins_loaded()
        hooks.emit("pre_llm_call", model=model_name, messages=payload)
    except Exception:
        pass

    api_payload = payload
    try:
        from .prompt_caching import apply_anthropic_cache_control, should_apply_cache_control

        if should_apply_cache_control(client):
            api_payload = apply_anthropic_cache_control(payload)
    except Exception:
        api_payload = payload

    from .delta_stream import get_sink
    from .openai_client import OpenAIClient as OpenAIClient

    checkpoint_execution()
    with account_provider_call(client, model_name):
        if get_sink() is not None or current_control() is not None:
            parts = stream_to_sink_fn(client, model_name, api_payload)
        elif isinstance(client, OpenAIClient) and hasattr(client, "chat_with_retry"):
            parts = client.chat_with_retry(model_name, api_payload)
        else:
            parts = list(client.chat_stream(model_name, api_payload))
    response = "".join(parts)
    checkpoint_execution()

    try:
        from .unicode_utils import sanitize_surrogates

        response = sanitize_surrogates(response)
    except Exception:
        response = response.encode("utf-8", errors="replace").decode("utf-8")

    try:
        from .plugin_hooks import hooks

        hooks.emit("post_llm_call", model=model_name, messages=payload, response=response)
    except Exception:
        pass

    try:
        import logging

        from .secrets_scanner import scan

        scan_result = scan(response, redact=True)
        if scan_result.found:
            names = ", ".join(set(match["name"] for match in scan_result.matches))
            logging.getLogger(__name__).warning(
                "[secrets_scanner] Segredos na resposta do modelo: %s. Redagidos.", names
            )
            response = scan_result.redacted_text
    except Exception:
        pass

    return response


def parse_provider_context_cap(error_text: str) -> int | None:
    """Extrai uma janela de contexto explícita de mensagens de erro de API."""
    import re

    match = re.search(r"maximum context length is (\d{3,})", error_text)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    match = re.search(r"context length of only (\d{3,})|context window of (\d{3,})", error_text)
    if match:
        try:
            return int(match.group(1) or match.group(2))
        except ValueError:
            return None
    return None


def texto_de_pseudo_json(resposta: str) -> str | None:
    """Conversa que um modelo pequeno embrulhou em JSON de ferramenta inexistente."""
    try:
        obj = json.loads(resposta.strip())
    except ValueError:
        return None
    args = obj.get("args") if isinstance(obj, dict) else None
    for chave in ("conteudo", "content", "text", "resposta", "message", "mensagem", "response"):
        if isinstance(args, dict) and isinstance(args.get(chave), str):
            return args[chave]
    return None
