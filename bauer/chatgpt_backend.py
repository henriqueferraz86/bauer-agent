"""Cliente para o backend do ChatGPT (Responses API) — login via browser.

Usa o token OAuth da conta ChatGPT (Plus/Pro/Team) para chamar o endpoint
`/responses`, billando na assinatura — igual ao Codex CLI. NÃO usa créditos
de API (sk-...).

Experimental: depende do backend do ChatGPT, não da API pública. Requer
assinatura ChatGPT ativa. Endpoint configurável via `openai.chatgpt_base_url`.

Formato da Responses API difere de /chat/completions:
  - request: {model, instructions, input:[{type:message, role, content:[...]}], stream}
  - SSE: eventos `response.output_text.delta` carregam o texto incremental.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from .http_shared import shared_ssl_context
from .logging_config import log_suppressed

from .openai_client import OpenAIClient, OpenAIClientError


# Endpoint padrão usado pelo Codex CLI (billa na assinatura ChatGPT).
DEFAULT_CHATGPT_BASE = "https://chatgpt.com/backend-api/codex"

# Candidatos que JÁ existiram ou podem existir neste backend. Não é a resposta —
# é só o conjunto que a sonda testa.
#
# Por que sondar em vez de manter lista fixa: o token OAuth do login ChatGPT
# tem escopos `openid profile email offline_access api.connectors.*` e o
# `GET /v1/models` devolve **403 missing scopes: api.model.read**. Não existe
# listagem. A lista fixa anterior (codex-mini-latest / o4-mini / o3-mini)
# apodreceu inteira: medido em 2026-08-07, os TRÊS respondem
# "not supported when using Codex with a ChatGPT account" — inclusive o que
# estava marcado como recomendado. Só `gpt-5.5` passou, de 31 testados.
# Ordem = preferência no menu (melhor primeiro).
#
# LIÇÃO: a primeira versão desta lista só tinha nomes da geração `gpt-5.x` e
# `codex-*` e concluiu "só gpt-5.5 funciona". Errado — faltavam os IDs atuais
# (`gpt-5.6-sol|terra|luna`, docs em learn.chatgpt.com/docs/models). Sonda só
# responde sobre o que você pergunta: ao acrescentar modelo novo aqui, conferir
# a lista oficial em vez de extrapolar padrão de nome.
CHATGPT_MODEL_CANDIDATES: tuple[str, ...] = (
    # Aceitos por conta com assinatura em 2026-12-30
    "gpt-6.2-sol", "gpt-6-sol", "gpt-6-luna",
    # Geração atual (GPT-5.6)
    "gpt-5.6-sol",           # flagship — recusado em conta free (2026-08-08)
    "gpt-5.6-terra",         # equilibrado, dia a dia
    "gpt-5.6-luna",          # mais rápido e barato
    "gpt-5.3-codex-spark",   # doc: "Available to ChatGPT Pro users"
    # Geração anterior
    "gpt-5.5", "gpt-5.4", "gpt-5.4-mini",
    # Nomes futuros plausíveis — sondar não custa e evita a lista envelhecer
    "gpt-5.7-sol", "gpt-5.7-terra", "gpt-5.7-luna", "gpt-6",
)

# `gpt-5.4-mini` fica fora do fallback: a OpenAI anunciou remoção do Codex em
# 31/08/2026 (substituto indicado: gpt-5.6-luna).
CHATGPT_DEPRECATED_MODELS: frozenset[str] = frozenset({"gpt-5.4", "gpt-5.4-mini"})

# Fallback quando a sonda não pôde rodar (sem rede, sem token). Medido em
# 2026-08-08 numa conta FREE — plano pago tende a aceitar mais (sol, spark).
CHATGPT_FALLBACK_MODELS: tuple[str, ...] = ("gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5")

# O catálogo oficial define ``medium`` como default para GPT-5.6. No Serve,
# Luna usa ``high`` por padrão para priorizar qualidade; outros modelos
# preservam o comportamento do backend até que tenham uma política explícita.
CHATGPT_REASONING_EFFORTS: dict[str, str] = {"gpt-5.6-luna": "high"}

_CACHE_TTL_SECONDS = 24 * 3600


def _codex_headers(access_token: str, account_id: str | None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "OpenAI-Beta": "responses=experimental",
        "originator": "codex_cli_rs",
        "session_id": str(uuid.uuid4()),
    }
    if account_id:
        headers["chatgpt-account-id"] = account_id
    return headers


def _model_is_accepted(
    model: str, headers: dict[str, str], base_url: str, timeout: float
) -> bool | None:
    """O backend aceita este modelo? ``None`` = não deu para saber.

    Manda o menor request possível e fecha o stream assim que sabe o status —
    modelo aceito custa alguns tokens da assinatura, não uma resposta inteira.

    Distinguir ``False`` (400 "not supported") de ``None`` (rede caiu, 5xx,
    429) importa: tratar falha de rede como recusa faz modelo sumir e voltar
    da lista entre duas sondas — visto ao vivo com `gpt-5.4-mini`. Só o 400
    explícito é veredito.
    """
    body = {
        "model": model,
        "input": [{"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
        "store": False,
    }
    try:
        with httpx.stream(
            "POST", f"{base_url}/responses", json=body, headers=headers,
            timeout=httpx.Timeout(connect=timeout, read=timeout, write=10.0, pool=5.0),
            verify=shared_ssl_context(),
        ) as response:
            status = response.status_code
            if status < 400:
                return True
            if status in (401, 403, 429) or status >= 500:
                return None    # problema de sessão/limite/servidor, não do modelo
            return False       # 400 & cia: o backend recusou ESTE modelo
    except Exception as exc:
        log_suppressed(f"chatgpt_backend.probe/{model}", exc)
        return None


def probe_supported_models(
    access_token: str,
    account_id: str | None = None,
    *,
    base_url: str = DEFAULT_CHATGPT_BASE,
    candidates: Sequence[str] | None = None,
    timeout: float = 20.0,
    max_workers: int = 6,
) -> list[str]:
    """Descobre quais modelos ESTA conta aceita, na ordem de `candidates`."""
    return _probe_with_verdicts(
        access_token, account_id, base_url=base_url, candidates=candidates,
        timeout=timeout, max_workers=max_workers,
    )[0]


def _probe_with_verdicts(
    access_token: str,
    account_id: str | None = None,
    *,
    base_url: str = DEFAULT_CHATGPT_BASE,
    candidates: Sequence[str] | None = None,
    timeout: float = 20.0,
    max_workers: int = 6,
) -> tuple[list[str], list[str]]:
    """(aceitos, inconclusivos) — inconclusivo é o que a rede não deixou saber."""
    names = list(candidates or CHATGPT_MODEL_CANDIDATES)
    headers = _codex_headers(access_token, account_id)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        verdicts = list(pool.map(
            lambda m: _model_is_accepted(m, headers, base_url, timeout), names
        ))
    aceitos = [n for n, v in zip(names, verdicts) if v is True]
    indefinidos = [n for n, v in zip(names, verdicts) if v is None]
    return aceitos, indefinidos


def _cache_path() -> Path:
    from .paths import get_bauer_home
    return get_bauer_home() / "chatgpt_models.json"


def discover_models(
    access_token: str,
    account_id: str | None = None,
    *,
    base_url: str = DEFAULT_CHATGPT_BASE,
    force: bool = False,
    ttl_seconds: int = _CACHE_TTL_SECONDS,
) -> list[str]:
    """Modelos aceitos, com cache em disco (a sonda custa ~20 requests)."""
    path = _cache_path()
    key = account_id or "default"

    if not force:
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            entry = cached.get(key) or {}
            fresh = (time.time() - float(entry.get("checked_at", 0))) < ttl_seconds
            if fresh and entry.get("models"):
                return list(entry["models"])
        except (OSError, ValueError, TypeError) as exc:
            log_suppressed("chatgpt_backend.discover_models/read_cache", exc)

    models, indefinidos = _probe_with_verdicts(
        access_token, account_id, base_url=base_url
    )
    if not models:
        # Sonda vazia = rede caiu ou token expirou. Não gravar: cachear vazio
        # deixaria o menu sem nenhuma opção por 24h.
        return list(CHATGPT_FALLBACK_MODELS)

    if indefinidos:
        # Lista incompleta: congelá-la por 24h esconderia modelo que existe.
        # Devolve o que deu para confirmar e sonda de novo na próxima.
        log_suppressed(
            "chatgpt_backend.discover_models/parcial",
            RuntimeError(f"sem veredito para: {', '.join(indefinidos)}"),
        )
        return models

    try:
        existing = {}
        if path.exists():
            existing = json.loads(path.read_text(encoding="utf-8"))
        existing[key] = {"models": models, "checked_at": time.time()}
        path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    except (OSError, ValueError) as exc:
        # Cache é otimização, nunca motivo de falha.
        log_suppressed("chatgpt_backend.discover_models/write_cache", exc)
    return models


class ChatGPTBackendClient(OpenAIClient):
    """Subclasse do OpenAIClient que fala a Responses API do backend ChatGPT.

    Reaproveita is_alive/list_models/show_model/chat_with_retry do pai, mas
    sobrescreve chat_stream para o formato Responses e usa headers do Codex.
    """

    def __init__(
        self,
        access_token: str,
        account_id: str | None = None,
        *,
        base_url: str = DEFAULT_CHATGPT_BASE,
        timeout_seconds: int = 60,
        model: str = "codex-mini-latest",
    ):
        super().__init__(
            host=base_url,
            timeout_seconds=timeout_seconds,
            api_key=access_token,
            model=model,
        )
        # O pai só guarda o token dentro do header Authorization; list_models
        # precisa dele solto para sondar.
        self._access_token = access_token
        self._account_id = account_id or ""
        # Headers que o backend do ChatGPT espera (estilo Codex CLI).
        self._headers["OpenAI-Beta"] = "responses=experimental"
        self._headers["originator"] = "codex_cli_rs"
        self._headers["session_id"] = str(uuid.uuid4())
        if self._account_id:
            self._headers["chatgpt-account-id"] = self._account_id

    # ── A Responses API não expõe /v1/models neste backend ──────────────────
    def is_alive(self) -> tuple[bool, str]:
        # Sem endpoint de health barato — assume vivo; erros aparecem no chat.
        return True, ""

    def list_models(self) -> list[str]:
        """Modelos que ESTA conta aceita (sondados, com cache de 24h)."""
        return discover_models(
            self._access_token, self._account_id or None, base_url=self.host
        )

    def has_model(self, name: str) -> bool:
        return True

    @property
    def supports_native_tools(self) -> bool:
        """The Responses bridge can round-trip Agno function calls."""
        return True

    def chat_with_tools(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict],
        tool_choice: str = "auto",
        *,
        on_delta: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Adapt Responses SSE to the native agent's content/tool_calls contract.

        The ChatGPT backend requires streaming even without a render callback.
        Reusing its event parser also preserves function outputs and usage;
        the inherited OpenAI method targets an unsupported chat/completions URL.
        """
        parts: list[str] = []
        calls: list[dict] = []
        for event in self.chat_stream_events(
            model, messages, tools=tools, tool_choice=tool_choice,
        ):
            if event.get("type") == "text_delta":
                delta = str(event.get("delta") or "")
                parts.append(delta)
                if on_delta is not None:
                    try:
                        on_delta(delta)
                    except Exception as exc:  # noqa: BLE001 — rendering is auxiliary
                        log_suppressed("chatgpt_backend.on_delta", exc)
            elif event.get("type") == "tool_call":
                calls.append(event["tool_call"])
        return {"content": "".join(parts) or None, "tool_calls": calls or None}

    # ── Tradução chat/completions → Responses API ───────────────────────────
    @staticmethod
    def _to_responses_input(messages: list[dict]) -> tuple[str, list[dict]]:
        """Separa instruções e converte mensagens Agno para ``Responses input``.

        O endpoint ChatGPT não aceita ``role=tool`` como uma mensagem comum:
        resultados de funções usam o item ``function_call_output`` e a
        solicitação do assistant usa ``function_call``.
        """
        instructions = ""
        items: list[dict] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if not isinstance(content, str):
                # content já em partes (multimodal) — serializa texto simples
                content = json.dumps(content, ensure_ascii=False)
            if role == "system":
                instructions = (instructions + "\n\n" + content).strip() if instructions else content
                continue
            if role == "tool":
                items.append({
                    "type": "function_call_output",
                    "call_id": str(msg.get("tool_call_id") or ""),
                    "output": content,
                })
                continue
            if role == "assistant" and msg.get("tool_calls"):
                if content:
                    items.append({
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": content}],
                    })
                for call in msg.get("tool_calls") or []:
                    function = call.get("function") or {}
                    items.append({
                        "type": "function_call",
                        "call_id": str(call.get("id") or ""),
                        "name": str(function.get("name") or call.get("name") or ""),
                        "arguments": str(function.get("arguments") or call.get("arguments") or "{}"),
                    })
                continue
            # assistant usa output_text; user usa input_text
            part_type = "output_text" if role == "assistant" else "input_text"
            items.append({
                "type": "message",
                "role": role if role in ("user", "assistant") else "user",
                "content": [{"type": part_type, "text": content}],
            })
        return instructions, items

    @staticmethod
    def _responses_tools(tools: list[dict] | None) -> list[dict]:
        """Converte o formato OpenAI/Agno para o formato Responses API."""
        converted: list[dict] = []
        for tool in tools or []:
            function = tool.get("function") if isinstance(tool, dict) else None
            if not isinstance(function, dict):
                function = tool if isinstance(tool, dict) else {}
            name = str(function.get("name") or "").strip()
            if not name:
                continue
            item = {
                "type": "function",
                "name": name,
                "description": str(function.get("description") or ""),
                "parameters": function.get("parameters") or {
                    "type": "object", "properties": {},
                },
            }
            if "strict" in function:
                item["strict"] = bool(function["strict"])
            converted.append(item)
        return converted

    @staticmethod
    def _tool_call_from_item(item: dict) -> tuple[str, dict] | None:
        if str(item.get("type") or "") != "function_call":
            return None
        call_id = str(item.get("call_id") or item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not call_id or not name:
            return None
        return call_id, {
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": str(item.get("arguments") or ""),
            },
        }

    def chat_stream_events(
        self,
        model: str,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        tool_choice: Any | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream text and normalized function-call events from Responses."""
        from .execution_control import checkpoint_execution
        checkpoint_execution()
        self.last_usage = {}
        instructions, input_items = self._to_responses_input(messages)
        body: dict[str, Any] = {
            "model": model or self.default_model,
            "input": input_items,
            "stream": True,
            "store": False,
        }
        response_tools = self._responses_tools(tools)
        if response_tools:
            body["tools"] = response_tools
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
        reasoning_effort = CHATGPT_REASONING_EFFORTS.get(str(body["model"]).lower())
        if reasoning_effort:
            body["reasoning"] = {"effort": reasoning_effort}
        if instructions:
            body["instructions"] = instructions

        url = f"{self.host}/responses"
        _err_status = 0
        _err_body = ""
        calls: dict[str, dict[str, Any]] = {}
        call_order: list[str] = []
        item_to_call: dict[str, str] = {}

        try:
            checkpoint_execution()
            with httpx.stream(
                "POST",
                url,
                json=body,
                headers=self._headers,
                timeout=httpx.Timeout(connect=float(self.timeout), read=300.0, write=10.0, pool=5.0),
                verify=shared_ssl_context(),
            ) as response:
                if response.status_code >= 400:
                    _err_status = response.status_code
                    try:
                        chunks: list[bytes] = []
                        for chunk in response.iter_bytes():
                            chunks.append(chunk)
                            if sum(len(c) for c in chunks) > 1200:
                                break
                        _err_body = b"".join(chunks).decode("utf-8", errors="replace")[:800]
                    except Exception:
                        _err_body = ""
                else:
                    for line in response.iter_lines():
                        checkpoint_execution()
                        if not line or not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        try:
                            evt = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        etype = str(evt.get("type") or "")
                        if etype == "response.output_text.delta":
                            delta = evt.get("delta", "")
                            if delta:
                                yield {"type": "text_delta", "delta": delta}
                        elif etype in {"response.output_item.added", "response.output_item.done"}:
                            item = evt.get("item") or {}
                            parsed = self._tool_call_from_item(item)
                            if parsed:
                                call_id, call = parsed
                                calls[call_id] = call
                                if call_id not in call_order:
                                    call_order.append(call_id)
                                if item.get("id"):
                                    item_to_call[str(item["id"])] = call_id
                        elif etype == "response.function_call_arguments.delta":
                            key = str(evt.get("item_id") or evt.get("call_id") or "")
                            call_id = item_to_call.get(key, key)
                            if call_id in calls:
                                calls[call_id]["function"]["arguments"] += str(evt.get("delta") or "")
                        elif etype == "response.function_call_arguments.done":
                            key = str(evt.get("item_id") or evt.get("call_id") or "")
                            call_id = item_to_call.get(key, key)
                            if call_id in calls and evt.get("arguments") is not None:
                                calls[call_id]["function"]["arguments"] = str(evt["arguments"])
                        elif etype == "response.completed":
                            response_data = evt.get("response") or {}
                            usage = response_data.get("usage")
                            if isinstance(usage, dict):
                                self.last_usage = dict(usage)
                            for item in response_data.get("output") or []:
                                parsed = self._tool_call_from_item(item)
                                if parsed:
                                    call_id, call = parsed
                                    calls[call_id] = call
                                    if call_id not in call_order:
                                        call_order.append(call_id)
                        elif etype == "error":
                            err = evt.get("error") or evt
                            raise OpenAIClientError(
                                f"[ChatGPT] Erro no stream: {err.get('message', err)}"
                            )
        except httpx.ConnectError as exc:
            raise OpenAIClientError(
                f"Conexao recusada em {self.host}.\nVerifique sua conexao."
            ) from exc
        except httpx.TimeoutException:
            raise OpenAIClientError(f"Timeout ({self.timeout}s) em {self.host}.")
        except httpx.HTTPError as exc:
            raise OpenAIClientError(f"Erro HTTP: {exc}") from exc

        if _err_status:
            if _err_status in (401, 403):
                raise OpenAIClientError(
                    "[ChatGPT] Token OAuth invalido ou expirado.\n"
                    "  - Refaca o login: bauer auth login -p openai\n"
                    "  - Confirme que sua assinatura ChatGPT (Plus/Pro) esta ativa\n"
                    f"  - Detalhe: {_err_body}"
                )
            raise OpenAIClientError(
                f"[ChatGPT] HTTP {_err_status} no backend.\n  Detalhe: {_err_body}"
            )
        for call_id in call_order:
            call = calls[call_id]
            call["function"]["arguments"] = call["function"]["arguments"] or "{}"
            yield {"type": "tool_call", "tool_call": call}

    def chat_stream(self, model: str, messages: list[dict]) -> Iterator[str]:
        """Streaming via Responses API. Yields deltas de texto."""
        for event in self.chat_stream_events(model, messages):
            if event.get("type") == "text_delta":
                yield str(event.get("delta") or "")
