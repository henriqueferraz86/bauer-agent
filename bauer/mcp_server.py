"""Bauer Agent como servidor MCP: outro assistente (ex.: Bauer Voice) pede trabalho aqui.

Quem chama é outro modelo, não o operador. Por isso esta porta não aprova nada:
ação sensível espera o clique no painel, e um "sim" em texto não vale como aceite.
Tem chave e porta próprias; não dá acesso às rotas do painel.
"""

from __future__ import annotations

import hmac
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

KEY_ENV = "BAUER_MCP_KEY"
DEFAULT_PORT = 8011
MIN_KEY_CHARS = 32
MAX_BODY_BYTES = 256 * 1024
MAX_MESSAGE_CHARS = 20_000
MAX_ACTIVE_JOBS = 2
WAIT_SECONDS = 40.0
_KEEP_SECONDS = 24 * 3600
_SESSION_PREFIX = "mcp-"
_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")


class McpToolFailure(Exception):
    """Erro que o assistente pode ler e contar ao usuário."""


@dataclass
class McpBackend:
    """O que o serve empresta à porta MCP."""

    # (mensagem, sessão, projeto, avisa_run_id) -> resposta final; levanta em falha.
    run_turn: Callable[[str, str, str | None, Callable[[str], None]], str]
    run_status: Callable[[str], str | None]
    cancel_run: Callable[[str], Any]
    projects: Callable[[], list[dict[str, Any]]]
    tasks: Callable[[str | None], list[Any]]


@dataclass
class _Job:
    id: str
    session_id: str
    started_at: float
    run_id: str = ""
    answer: str = ""
    error: str = ""
    stop_requested: bool = False
    done: threading.Event = field(default_factory=threading.Event)


class McpJobs:
    """Pedidos em segundo plano: a chamada devolve a resposta ou o número da tarefa."""

    def __init__(self, backend: McpBackend, *, wait_seconds: float = WAIT_SECONDS) -> None:
        self._backend = backend
        self._wait = wait_seconds
        self._jobs: dict[str, _Job] = {}
        self._lock = threading.Lock()

    def ask(self, message: str, project: str = "", conversation: str = "") -> dict[str, Any]:
        text = message.strip()
        if not text or len(text) > MAX_MESSAGE_CHARS:
            raise McpToolFailure(f"mensagem vazia ou acima de {MAX_MESSAGE_CHARS} caracteres")
        project_id = self._project_id(project)
        with self._lock:
            self._forget_old()
            # Só conversas nascidas aqui: as do painel são do operador.
            if conversation and conversation not in {job.session_id for job in self._jobs.values()}:
                raise McpToolFailure("conversa desconhecida; omita o campo para começar outra")
            active = [job for job in self._jobs.values() if not job.done.is_set()]
            if len(active) >= MAX_ACTIVE_JOBS:
                raise McpToolFailure("já há tarefas demais em andamento; espere ou pare uma delas")
            if any(job.session_id == conversation for job in active):
                raise McpToolFailure("esta conversa ainda tem uma tarefa em andamento")
            job = _Job(uuid.uuid4().hex[:12], conversation or _SESSION_PREFIX + uuid.uuid4().hex, time.time())
            self._jobs[job.id] = job
        threading.Thread(target=self._work, args=(job, text, project_id), name=f"mcp-{job.id}", daemon=True).start()
        return self._wait_for(job)

    def progress(self, job_id: str) -> dict[str, Any]:
        return self._wait_for(self._job(job_id))

    def stop(self, job_id: str) -> dict[str, Any]:
        job = self._job(job_id)
        with self._lock:
            job.stop_requested = True
            run_id = job.run_id
        if run_id and not job.done.is_set():
            self._backend.cancel_run(run_id)
        job.done.wait(5)
        return self._describe(job)

    def projects(self) -> dict[str, Any]:
        return {"projetos": [str(item.get("name") or "") for item in self._backend.projects()]}

    def board(self, project: str = "") -> dict[str, Any]:
        tasks = self._backend.tasks(self._project_id(project))
        groups: dict[str, list[str]] = {}
        for task in tasks:
            groups.setdefault(str(getattr(task, "status", "")), []).append(str(getattr(task, "title", ""))[:120])
        return {"total": len(tasks), "tarefas": {
            status: {"quantidade": len(titles), "titulos": titles[:10]} for status, titles in groups.items()}}

    def _project_id(self, wanted: str) -> str | None:
        name = wanted.strip().casefold()
        if not name:
            return None
        found = [item for item in self._backend.projects()
                 if name in (str(item.get("name", "")).casefold(), str(item.get("id", "")))]
        if len(found) != 1:
            raise McpToolFailure("projeto não encontrado ou repetido; use um nome de bauer_projetos")
        return str(found[0]["id"])

    def _work(self, job: _Job, text: str, project_id: str | None) -> None:
        def started(run_id: str) -> None:
            with self._lock:
                job.run_id = run_id
                stop = job.stop_requested
            if stop:
                self._backend.cancel_run(run_id)

        try:
            job.answer = self._backend.run_turn(text, job.session_id, project_id, started)
        except McpToolFailure as exc:
            job.error = str(exc)
        except Exception as exc:  # noqa: BLE001 - vira desfecho da tarefa; o detalhe fica no log
            logger.warning("mcp: tarefa falhou (%s)", type(exc).__name__)
            job.error = "o Bauer não conseguiu concluir; veja os detalhes no painel"
        finally:
            job.done.set()

    def _job(self, job_id: str) -> _Job:
        with self._lock:
            job = self._jobs.get(job_id.strip())
        if job is None:
            raise McpToolFailure("tarefa não encontrada")
        return job

    def _wait_for(self, job: _Job) -> dict[str, Any]:
        deadline = time.monotonic() + self._wait
        while not job.done.wait(min(1.0, max(0.0, deadline - time.monotonic()))):
            # Esperando o operador não adianta segurar a conversa.
            if time.monotonic() >= deadline or self._waiting_approval(job):
                break
        return self._describe(job)

    def _waiting_approval(self, job: _Job) -> bool:
        return bool(job.run_id) and self._backend.run_status(job.run_id) == "waiting_approval"

    def _describe(self, job: _Job) -> dict[str, Any]:
        base: dict[str, Any] = {"tarefa": job.id, "conversa": job.session_id}
        if job.done.is_set():
            if job.stop_requested and not job.answer:
                return {**base, "situacao": "parada"}
            if job.error:
                return {**base, "situacao": "falhou", "motivo": job.error}
            return {**base, "situacao": "concluida", "resposta": job.answer}
        if self._waiting_approval(job):
            return {**base, "situacao": "aguardando_aprovacao",
                    "aviso": "O usuário precisa aprovar no painel do Bauer Agent, em Aprovações. Não é possível aprovar por aqui."}
        return {**base, "situacao": "em_andamento", "segundos": int(time.time() - job.started_at),
                "aviso": "Use bauer_andamento com o número da tarefa para buscar o resultado."}

    def _forget_old(self) -> None:
        limit = time.time() - _KEEP_SECONDS
        for key in [k for k, job in self._jobs.items() if job.done.is_set() and job.started_at < limit]:
            del self._jobs[key]


def _tool(name: str, description: str, *, read_only: bool, required: tuple[str, ...] = (), **fields: str) -> dict[str, Any]:
    return {
        "name": name, "description": description,
        "inputSchema": {"type": "object", "additionalProperties": False, "required": list(required),
                        "properties": {key: {"type": "string", "description": text} for key, text in fields.items()}},
        "annotations": {"readOnlyHint": read_only, "openWorldHint": not read_only},
    }


TOOLS = [
    _tool("bauer_pedir",
          "Faz uma pergunta ou pede uma tarefa ao Bauer Agent. Devolve a resposta ou, se demorar, o número da tarefa. "
          "Ação sensível só segue depois que o usuário aprovar no painel do Bauer Agent.",
          read_only=False, required=("mensagem",),
          mensagem="O pedido completo do usuário, com o contexto necessário.",
          projeto="Nome do projeto, como em bauer_projetos. Vazio usa o projeto ativo.",
          conversa="Valor 'conversa' de uma resposta anterior, para continuar o mesmo assunto."),
    _tool("bauer_andamento", "Mostra a situação e a resposta de uma tarefa pedida com bauer_pedir.",
          read_only=True, required=("tarefa",), tarefa="Número da tarefa."),
    _tool("bauer_parar", "Para uma tarefa em andamento pedida com bauer_pedir.",
          read_only=False, required=("tarefa",), tarefa="Número da tarefa."),
    _tool("bauer_projetos", "Lista os nomes dos projetos registrados no Bauer Agent.", read_only=True),
    _tool("bauer_quadro", "Resume o quadro de tarefas de um projeto, por situação.",
          read_only=True, projeto="Nome do projeto. Vazio usa o projeto ativo."),
]


def _call(jobs: McpJobs, name: str, arguments: Any) -> dict[str, Any]:
    tool = next((item for item in TOOLS if item["name"] == name), None)
    if tool is None:
        raise McpToolFailure("função desconhecida")
    allowed = tool["inputSchema"]["properties"]
    args = arguments if arguments is not None else {}
    if not isinstance(args, dict) or set(args) - set(allowed) or any(not isinstance(v, str) for v in args.values()):
        raise McpToolFailure("argumentos inválidos")
    if any(not args.get(key, "").strip() for key in tool["inputSchema"]["required"]):
        raise McpToolFailure("falta um campo obrigatório")
    if name == "bauer_pedir":
        return jobs.ask(args["mensagem"], args.get("projeto", ""), args.get("conversa", ""))
    if name == "bauer_andamento":
        return jobs.progress(args["tarefa"])
    if name == "bauer_parar":
        return jobs.stop(args["tarefa"])
    if name == "bauer_projetos":
        return jobs.projects()
    return jobs.board(args.get("projeto", ""))


def handle(jobs: McpJobs, message: Any) -> dict[str, Any] | None:
    """Uma mensagem JSON-RPC; ``None`` para notificações."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "pedido inválido"}}
    if "id" not in message:
        return None
    method, params = message["method"], message.get("params") or {}
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    if not isinstance(params, dict):
        return {**reply, "error": {"code": -32602, "message": "parâmetros inválidos"}}
    if method == "initialize":
        from . import __version__

        wanted = params.get("protocolVersion")
        return {**reply, "result": {
            "protocolVersion": wanted if wanted in _PROTOCOLS else _PROTOCOLS[0],
            "capabilities": {"tools": {}}, "serverInfo": {"name": "bauer-agent", "version": __version__}}}
    if method == "ping":
        return {**reply, "result": {}}
    if method == "tools/list":
        return {**reply, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            output, failed = _call(jobs, str(params.get("name") or ""), params.get("arguments")), False
        except McpToolFailure as exc:
            output, failed = {"erro": str(exc)}, True
        except Exception as exc:  # noqa: BLE001 - o detalhe interno não sai por esta porta
            logger.warning("mcp: %s falhou (%s)", params.get("name"), type(exc).__name__)
            output, failed = {"erro": "falha interna do Bauer"}, True
        return {**reply, "result": {
            "content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}], "isError": failed}}
    return {**reply, "error": {"code": -32601, "message": "método desconhecido"}}


def build_mcp_app(backend: McpBackend, key: str, *, wait_seconds: float = WAIT_SECONDS) -> Any:
    from fastapi import FastAPI, Request
    from fastapi.concurrency import run_in_threadpool
    from fastapi.responses import JSONResponse, Response

    if len(key) < MIN_KEY_CHARS:
        raise ValueError(f"{KEY_ENV} precisa de pelo menos {MIN_KEY_CHARS} caracteres")
    jobs = McpJobs(backend, wait_seconds=wait_seconds)
    app = FastAPI(title="Bauer Agent MCP", docs_url=None, redoc_url=None, openapi_url=None)

    async def mcp(request: Request) -> Response:
        # Navegador manda Origin; nenhum cliente MCP legítimo desta porta é uma página.
        if request.headers.get("origin"):
            return JSONResponse({"error": "origem não permitida"}, status_code=403)
        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(presented.encode(), key.encode()):
            return JSONResponse({"error": "chave inválida"}, status_code=401)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return JSONResponse({"error": "pedido grande demais"}, status_code=413)
        try:
            message = json.loads(bytes(body))
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON inválido"}},
                                status_code=400)
        answer = await run_in_threadpool(handle, jobs, message)
        return Response(status_code=202) if answer is None else JSONResponse(answer)

    app.add_route("/mcp", mcp, methods=["POST"])
    return app


def serve_in_background(app: Any, host: str, port: int) -> Any:
    """Sobe a porta MCP no mesmo processo do painel, que tem os runs e as aprovações."""
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    threading.Thread(target=server.run, name="bauer-mcp", daemon=True).start()
    return server
