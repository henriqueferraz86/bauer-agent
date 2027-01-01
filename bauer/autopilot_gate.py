"""Porteiro do autopilot: a única saída do container isolado (plano 070).

Atende duas coisas e nada mais: pedidos de modelo, feitos com a conta do operador
sem entregá-la ao container, e túneis HTTPS para endereços públicos. Os logins
chegam pela entrada padrão; em variável de ambiente, ``docker inspect`` os mostraria.
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import logging
import select
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

logger = logging.getLogger(__name__)

PORT = 8080
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_TOKENS = 8192
_IDLE_SECONDS = 60
# Lista fechada: campos como ``models`` e ``plugins`` trocariam o modelo ou o preço.
_ALLOWED_FIELDS = frozenset({
    "messages", "tools", "tool_choice", "temperature", "top_p", "max_tokens", "stop", "response_format",
})

# (corpo já filtrado, modelo) -> resposta no formato chat/completions, com ``usage``.
Upstream = Callable[[dict[str, Any], str], dict[str, Any]]


#: Depois de uma falha, a reserva responde direto; a espera dobra a cada nova falha do principal.
_REST_SECONDS = 60
_MAX_REST_SECONDS = 900


class NotCharged(Exception):
    """O provedor recusou ou nem foi alcançado: não houve resposta, então não há cobrança."""


class GateRefusal(Exception):
    """Pedido recusado; a mensagem pode voltar ao container."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass
class GateLimits:
    max_requests: int
    max_tokens: int
    max_cost_usd: float
    expires_at: float


@dataclass
class ModelGate:
    """Confere senha, modelo e saldo antes de usar a conta do operador."""

    token: str
    models: dict[str, Upstream]
    limits: GateLimits
    clock: Callable[[], float] = time.time
    # Reserva escolhida pelo operador: principal -> outro modelo liberado.
    reserve: dict[str, str] = field(default_factory=dict)
    # Assinatura: falha não deixa dólar em aberto, só o pedido, que já foi contado.
    prepaid: frozenset[str] = frozenset()
    on_balance: Callable[[dict[str, Any]], None] | None = None
    requests: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    usage_unknown: bool = False
    # O que fechou o porteiro, para o operador ler; o container só vê o pedido recusado.
    closed_by: str = ""
    # Última ferramenta pedida pelo modelo: mostra de fora que o trabalho anda.
    last_tool: str = ""
    _rest_until: float = 0.0
    _failures: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def authorized(self, presented: str) -> bool:
        return bool(self.token) and hmac.compare_digest(presented.encode(), self.token.encode())

    def ensure_open(self) -> None:
        if self.clock() >= self.limits.expires_at:
            raise GateRefusal(403, "tempo da execução esgotado")

    def complete(self, body: dict[str, Any]) -> dict[str, Any]:
        model = str(body.get("model") or "")
        upstream = self.models.get(model)
        if upstream is None:
            raise GateRefusal(403, "modelo não liberado para esta execução")
        clean = {key: value for key, value in body.items() if key in _ALLOWED_FIELDS}
        wanted = clean.get("max_tokens")
        clean["max_tokens"] = min(wanted, MAX_OUTPUT_TOKENS) if isinstance(wanted, int) and wanted > 0 else MAX_OUTPUT_TOKENS
        # Um pedido por vez: em paralelo, vários passariam pelo mesmo saldo.
        with self._lock:
            try:
                spare = self.reserve.get(model)
                resting = spare is not None and self.clock() < self._rest_until
                answer = None if resting else self._ask(upstream, clean, model)
                if answer is not None and spare is not None:
                    self._failures = 0
                if answer is None and spare is not None:
                    if not resting:
                        self._rest_until = self.clock() + min(_REST_SECONDS * 2**self._failures, _MAX_REST_SECONDS)
                        self._failures = min(self._failures + 1, 10)
                    model = spare
                    answer = self._ask(self.models[model], clean, model)
                if answer is None:
                    raise GateRefusal(502, "o provedor do modelo falhou")
                self.last_tool = _asked_tool(answer) or self.last_tool
                usage = answer.get("usage") or {}
                total = int(usage.get("total_tokens") or 0)
                cost = usage.get("cost")
                if total <= 0 or not isinstance(cost, (int, float)) or cost < 0:
                    self.usage_unknown = True
                else:
                    self.tokens += total
                    self.cost_usd += float(cost)
            finally:
                if self.on_balance is not None:
                    self.on_balance(self.balance())
        return answer

    def _ask(self, upstream: Upstream, body: dict[str, Any], model: str) -> dict[str, Any] | None:
        try:
            self._check_balance()
        except GateRefusal as refusal:
            self.closed_by = refusal.reason
            raise
        self.requests += 1
        try:
            return upstream(dict(body), model)
        except Exception as exc:  # noqa: BLE001 - o detalhe pode conter a chave
            logger.warning("porteiro: modelo falhou (%s)", type(exc).__name__)
            if model not in self.prepaid and not isinstance(exc, NotCharged):
                # O pedido pode ter sido cobrado; sem saber quanto, não há saldo a conferir.
                self.usage_unknown = True
            return None

    def balance(self) -> dict[str, Any]:
        return {"requests": self.requests, "tokens": self.tokens, "cost_usd": round(self.cost_usd, 6),
                "unknown": self.usage_unknown, **({"last_tool": self.last_tool} if self.last_tool else {}), **({"closed_by": self.closed_by} if self.closed_by else {})}

    def _check_balance(self) -> None:
        self.ensure_open()
        if self.usage_unknown:
            raise GateRefusal(403, "gasto desconhecido em um pedido anterior; execução encerrada")
        if self.requests >= self.limits.max_requests:
            raise GateRefusal(403, "limite de pedidos atingido")
        if self.tokens >= self.limits.max_tokens:
            raise GateRefusal(403, "limite de tokens atingido")
        if self.cost_usd >= self.limits.max_cost_usd:
            raise GateRefusal(403, "limite de custo atingido")


def _asked_tool(answer: dict[str, Any]) -> str:
    try:
        name = answer["choices"][0]["message"]["tool_calls"][-1]["function"]["name"]
    except (KeyError, IndexError, TypeError):
        return ""
    return name[:60] if isinstance(name, str) else ""


def as_stream(answer: dict[str, Any]) -> bytes:
    """A resposta pronta no formato em partes, que o Agno pede. O saldo só fecha com ela inteira."""
    base = {"id": str(answer.get("id") or "porteiro"), "object": "chat.completion.chunk",
            "created": int(answer.get("created") or time.time()), "model": answer.get("model")}
    parts = []
    for choice in answer.get("choices") or []:
        message = choice.get("message") or {}
        delta: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
        if message.get("tool_calls"):
            delta["tool_calls"] = [{**call, "index": index} for index, call in enumerate(message["tool_calls"])]
        index = choice.get("index", 0)
        parts.append({**base, "choices": [{"index": index, "delta": delta, "finish_reason": None}]})
        parts.append({**base, "choices": [{"index": index, "delta": {}, "finish_reason": choice.get("finish_reason") or "stop"}]})
    parts.append({**base, "choices": [], "usage": answer.get("usage")})
    return b"".join(b"data: " + json.dumps(part).encode() + b"\n\n" for part in parts) + b"data: [DONE]\n\n"


def openrouter_upstream(api_key: str, *, timeout: float = 120.0) -> Upstream:
    import httpx

    def call(body: dict[str, Any], model: str) -> dict[str, Any]:
        try:
            response = httpx.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={**body, "model": model, "usage": {"include": True}},
                timeout=timeout,
            )
            response.raise_for_status()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # Só o tipo: a mensagem do httpx pode trazer o pedido.
            raise NotCharged(type(exc).__name__) from None
        return response.json()

    return call


def chatgpt_upstream(access_token: str, account_id: str, *, timeout: int = 120) -> Upstream:
    """Assinatura do ChatGPT: custo em dólar zero, limitada por pedidos, tokens e tempo."""
    from .chatgpt_backend import ChatGPTBackendClient

    def call(body: dict[str, Any], model: str) -> dict[str, Any]:
        client = ChatGPTBackendClient(access_token, account_id, timeout_seconds=timeout, model=model)
        text: list[str] = []
        calls: list[dict[str, Any]] = []
        for event in client.chat_stream_events(
            model, body.get("messages") or [], tools=body.get("tools"), tool_choice=body.get("tool_choice"),
        ):
            if event.get("type") == "text_delta":
                text.append(str(event.get("delta") or ""))
            elif event.get("type") == "tool_call" and event.get("tool_call"):
                calls.append(event["tool_call"])
        raw = getattr(client, "last_usage", None) or {}
        sent, received = int(raw.get("input_tokens") or 0), int(raw.get("output_tokens") or 0)
        message: dict[str, Any] = {"role": "assistant", "content": "".join(text) or None}
        if calls:
            message["tool_calls"] = calls
        return {
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": sent, "completion_tokens": received,
                      "total_tokens": sent + received, "cost": 0.0},
        }

    return call


def public_ipv4(host: str, *, resolve: Callable[..., Any] = socket.getaddrinfo) -> str:
    """Endereço público de ``host``. Basta um endereço interno na resposta para recusar."""
    try:
        found = {item[4][0] for item in resolve(host, 443, socket.AF_INET, socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        raise GateRefusal(502, "endereço não encontrado") from None
    # ``is_global`` também barra 100.64.0.0/10, usada pelo Tailscale; ``is_private`` não.
    if not found or any(not ipaddress.ip_address(ip).is_global or ipaddress.ip_address(ip).is_multicast for ip in found):
        raise GateRefusal(403, "endereço interno bloqueado")
    return sorted(found)[0]


def _relay(left: socket.socket, right: socket.socket, still_open: Callable[[], None]) -> None:
    pair = {left: right, right: left}
    idle_since = time.monotonic()
    while time.monotonic() - idle_since < _IDLE_SECONDS:
        still_open()
        ready, _, _ = select.select(list(pair), [], [], 1.0)
        for source in ready:
            data = source.recv(65536)
            if not data:
                return
            pair[source].sendall(data)
            idle_since = time.monotonic()


def build_server(gate: ModelGate, *, address: tuple[str, int] = ("0.0.0.0", PORT),
                 locate: Callable[[str], str] = public_ipv4) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        timeout = _IDLE_SECONDS

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - assinatura herdada
            return

        def _send(self, status: int, payload: dict[str, Any], *, stream: bool = False) -> None:
            data = as_stream(payload) if stream else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _refuse(self, refusal: GateRefusal) -> None:
            self.close_connection = True
            self._send(refusal.status, {"error": {"message": refusal.reason}})

        def do_POST(self) -> None:  # noqa: N802 - nome exigido pela biblioteca
            try:
                scheme, _, token = self.headers.get("Authorization", "").partition(" ")
                if scheme.lower() != "bearer" or not gate.authorized(token):
                    raise GateRefusal(401, "senha da execução inválida")
                if self.path != "/v1/chat/completions":
                    raise GateRefusal(404, "o porteiro só atende pedidos de modelo")
                size = self.headers.get("Content-Length", "")
                if not size.isdigit() or int(size) > MAX_BODY_BYTES:
                    raise GateRefusal(413, "pedido sem tamanho ou grande demais")
                try:
                    body = json.loads(self.rfile.read(int(size)))
                except ValueError:
                    body = None
                if not isinstance(body, dict):
                    raise GateRefusal(400, "pedido inválido")
                self._send(200, gate.complete(body), stream=body.get("stream") is True)
            except GateRefusal as refusal:
                self._refuse(refusal)

        def do_CONNECT(self) -> None:  # noqa: N802 - nome exigido pela biblioteca
            self.close_connection = True
            try:
                scheme, _, encoded = self.headers.get("Proxy-Authorization", "").partition(" ")
                try:
                    token = base64.b64decode(encoded).decode().partition(":")[2]
                except ValueError:
                    token = ""
                if scheme.lower() != "basic" or not gate.authorized(token):
                    raise GateRefusal(407, "senha da execução inválida")
                gate.ensure_open()
                host, _, port = self.path.rpartition(":")
                if port != "443":
                    raise GateRefusal(403, "só HTTPS é permitido")
                try:
                    # Conecta no IP conferido: resolver de novo permitiria trocar o destino.
                    remote = socket.create_connection((locate(host), 443), timeout=15)
                except OSError:
                    raise GateRefusal(502, "não foi possível conectar") from None
            except GateRefusal as refusal:
                self._refuse(refusal)
                return
            with remote:
                self.send_response(200, "Connection established")
                self.end_headers()
                try:
                    _relay(self.connection, remote, gate.ensure_open)
                except (OSError, GateRefusal):
                    logger.debug("túnel encerrado", exc_info=True)

    server = ThreadingHTTPServer(address, Handler)
    server.daemon_threads = True
    return server


def gate_from_config(config: dict[str, Any]) -> ModelGate:
    models: dict[str, Upstream] = {}
    for entry in config["models"]:
        if entry["provider"] == "openrouter":
            models[entry["model"]] = openrouter_upstream(entry["api_key"])
        elif entry["provider"] == "chatgpt":
            models[entry["model"]] = chatgpt_upstream(entry["access_token"], entry.get("account_id", ""))
        else:
            raise ValueError("provedor não suportado pelo porteiro")
    # O primeiro é o principal; o segundo, se houver, é a reserva que o operador escolheu.
    names = [entry["model"] for entry in config["models"]]
    return ModelGate(
        token=config["token"], models=models, limits=GateLimits(**config["limits"]),
        reserve={names[0]: names[1]} if len(names) > 1 and names[0] != names[1] else {},
        prepaid=frozenset(e["model"] for e in config["models"] if e["provider"] == "chatgpt"),
        on_balance=lambda balance: print("SALDO" + json.dumps(balance), flush=True),
    )


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    from .autopilot_worker import end_with_operator

    server = build_server(gate_from_config(json.loads(sys.stdin.readline())))
    end_with_operator()
    print("porteiro pronto", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
