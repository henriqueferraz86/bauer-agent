"""Tool Bridge do Bauer Agent (Fase 4/5).

Permite usar ferramentas mesmo com modelos sem tool calling nativo.
O modelo escreve intenção em JSON; o Bauer valida, sandboxa e executa.

Premortem item 4 — Tool Bridge inseguro:
  Três camadas obrigatórias:
  1. Allowlist de tools (nenhuma fora da lista executa)
  2. Sandbox de diretório (nenhum path sai do workspace)
  3. Regra clara antes de sobrescrever arquivo

Tools de arquivo (sempre disponíveis):
  list_dir    — lista conteúdo de diretório
  read_file   — lê arquivo de texto (limite 100 KB)
  write_file  — grava arquivo (overwrite=false por padrão)
  search_text — busca padrão em arquivos
  create_dir  — cria diretório recursivo no workspace
  delete_file — remove arquivo (não diretório)
  append_file — acrescenta conteúdo ao final de arquivo
  move_file   — move/renomeia arquivo dentro do workspace
  diff_files  — diff unificado entre dois arquivos

Tools de busca:
  glob_files    — encontra arquivos por padrão glob
  regex_search  — busca com regex real (suporta flags i/m/s)

Tools de utilidade:
  calculate     — avalia expressão matemática segura
  datetime_now  — data/hora atual formatada
  json_query    — consulta JSON por path simples
  encode_decode — base64 / URL / hex encode e decode

Tools opcionais (requerem ShellRunner):
  run_command — executa comando controlado

Tools web (requerem web_enabled=true):
  web_search   — pesquisa na web (DuckDuckGo)
  web_fetch    — busca conteúdo de URL
  http_request — HTTP GET/POST genérico com headers e body

Tools de agente (sempre disponíveis):
  patch          — edição cirúrgica find-and-replace em arquivo
  todo           — lista de tarefas da sessão (in-memory)
  memory         — key-value persistente em .bauer_memory.json
  execute_code   — sandbox Python via subprocess (timeout configurável)
  clarify        — pergunta ao usuário mid-task
  delegate_task  — delega subtarefa a sub-agente isolado
  vision_analyze — análise de imagem via modelo multimodal (requer llm_client)
  sqlite_query   — SELECT em arquivo SQLite (conexao somente leitura)
  mcp_list_servers — lista servidores MCP configurados (nao inicia nenhum)
  mcp_list_tools   — lista as tools de um servidor MCP, com os argumentos
  mcp_call       — chama tool em servidor MCP via stdio (requer pip install mcp)
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from .tool_policy import load_tool_policy
from .tool_schema import parameters_from_descriptions
from .tool_effects import call_has_side_effects as _call_has_side_effects
from .runtime_ids import get_runtime_ids
from .runtime_ids import reset_runtime_ids, set_runtime_ids  # noqa: F401 - API pública legada
from .tools.agent_misc import MiscToolsMixin
from .tools.browser import BrowserToolsMixin
from .tools.code_intel import CodeIntelToolsMixin
from .tools.cronjob import CronjobToolsMixin
from .tools.execution import ExecToolsMixin
from .tools.factory import FactoryToolsMixin
from .tools.fs import FsToolsMixin
from .tools.kanban import KanbanToolsMixin
from .tools.mcp import McpToolsMixin
from .tools.media import MediaToolsMixin
from .tools.media import _looks_multimodal  # noqa: F401 — re-export p/ testes
from .tools.memory import MemoryToolsMixin
from .tools.messaging import MessagingToolsMixin
from .tools.session import SessionToolsMixin
from .tools.skills import SkillsToolsMixin
from .tools.sqlite import _DEFAULT_ROWS as _SQLITE_DEFAULT_ROWS
from .tools.sqlite import SqliteToolsMixin
from .tools.utility import UtilityToolsMixin
from .tools.web import WebToolsMixin
from .unicode_utils import sanitize_surrogates as _sanitize_surrogates

_POLICY_APPROVAL_WAIT: ContextVar[bool] = ContextVar("policy_approval_wait", default=False)
# Turno sem operador na conversa (porta MCP): vale "enforce" mesmo que o router,
# compartilhado com o painel, esteja em "audit" ou "off".
_POLICY_ENFORCED: ContextVar[bool] = ContextVar("policy_enforced", default=False)


# Card do quadro: espera curta e uma ação que a pessoa aprovou depois de a espera vencer.
_APPROVAL_WAIT_S: ContextVar[float | None] = ContextVar("approval_wait_s", default=None)
_APPROVED_CALL: ContextVar[list[dict[str, str]] | None] = ContextVar("approved_call", default=None)


@contextmanager
def card_approvals(wait_s: float, approved: dict[str, str] | None):
    """``approved`` vale uma vez, só para a mesma ação com os mesmos argumentos."""
    wait = _APPROVAL_WAIT_S.set(wait_s)
    call = _APPROVED_CALL.set([approved] if approved else [])
    try:
        yield
    finally:
        _APPROVED_CALL.reset(call)
        _APPROVAL_WAIT_S.reset(wait)


def _use_approved_call(operation: str, tool_name: str, args: dict) -> bool:
    from .core.policy.approvals import _payload_digest

    calls = _APPROVED_CALL.get()
    wanted = {"operation": operation, "tool_name": tool_name, "payload_digest": _payload_digest(args)}
    if not calls or calls[0] != wanted:
        return False
    try:
        calls.pop()
    except IndexError:  # outra ferramenta do mesmo passo usou primeiro
        return False
    return True


def set_policy_approval_wait(enabled: bool):
    return _POLICY_APPROVAL_WAIT.set(enabled)


def reset_policy_approval_wait(token) -> None:
    _POLICY_APPROVAL_WAIT.reset(token)


@contextmanager
def enforced_policy():
    """Neste contexto, ação que pede aprovação espera a decisão, sem passar sozinha."""
    token = _POLICY_ENFORCED.set(True)
    try:
        yield
    finally:
        _POLICY_ENFORCED.reset(token)


logger = logging.getLogger(__name__)

try:
    from .schema_sanitizer import sanitize_tool_schemas as _sanitize_schemas
    _SCHEMA_SANITIZER_AVAILABLE = True
except ImportError:
    _SCHEMA_SANITIZER_AVAILABLE = False

try:
    from .approval import (
        check_all_command_guards as _check_command_guards,
        detect_hardline_command as _detect_hardline_command,
    )
    _APPROVAL_AVAILABLE = True
except ImportError:
    _APPROVAL_AVAILABLE = False

# P4: exceções e tipos compartilhados moram em tools/base.py para evitar import
# circular com os mixins. Re-exportadas aqui — `from bauer.tool_router import
# ToolError, SandboxError, DryRunResult` continua funcionando.
from .tools.base import DryRunResult, SandboxError, ToolError  # noqa: E402
from .tools.base import INNER_GOVERNED_CALL as _INNER_GOVERNED_CALL  # noqa: E402

# Níveis de permissão: do menos ao mais privilegiado
_PERMISSION_LEVELS = ("read", "write", "execute", "network", "system")
_RISK_LEVELS = ("low", "medium", "high", "critical")

# Mapa de metadados de segurança por tool
# permission_level: impacto máximo possível da tool
# risk_level: probabilidade × severidade de dano
# requires_approval: se True, deve exigir confirmação humana em produção
_TOOL_SECURITY: dict[str, dict] = {
    # Leitura — sem side effects
    "list_dir":       {"permission": "read",    "risk": "low",    "approval": False},
    "read_file":      {"permission": "read",    "risk": "low",    "approval": False},
    "search_text":    {"permission": "read",    "risk": "low",    "approval": False},
    "glob_files":     {"permission": "read",    "risk": "low",    "approval": False},
    "regex_search":   {"permission": "read",    "risk": "low",    "approval": False},
    "diff_files":     {"permission": "read",    "risk": "low",    "approval": False},
    "calculate":      {"permission": "read",    "risk": "low",    "approval": False},
    "datetime_now":   {"permission": "read",    "risk": "low",    "approval": False},
    "json_query":     {"permission": "read",    "risk": "low",    "approval": False},
    "encode_decode":  {"permission": "read",    "risk": "low",    "approval": False},
    "todo":           {"permission": "read",    "risk": "low",    "approval": False},
    "skills_list":    {"permission": "read",    "risk": "low",    "approval": False},
    "skill_view":     {"permission": "read",    "risk": "low",    "approval": False},
    "app_factory_status": {"permission": "read", "risk": "low",   "approval": False},
    "app_factory_score":  {"permission": "read", "risk": "low",   "approval": False},
    "verify_app":     {"permission": "execute", "risk": "medium", "approval": False},
    # memory set/delete grava .bauer_memory.json (impacto máximo = write).
    "memory":         {"permission": "write",   "risk": "low",    "approval": False},
    "session_search": {"permission": "read",    "risk": "low",    "approval": False},
    "kanban_read":    {"permission": "read",    "risk": "low",    "approval": False},
    # process START executa comando arbitrário → gate via command-guards +
    # ShellRunner.validate (ver execute()). approval LLM fica False p/ não
    # disparar em list/poll/kill/log (inofensivos); o start já é barrado pelos
    # guards determinísticos, sem custo de chamada de rede por ação.
    "process":        {"permission": "execute", "risk": "high",   "approval": False},
    "code_symbols":   {"permission": "read",    "risk": "low",    "approval": False},
    "find_definition":{"permission": "read",    "risk": "low",    "approval": False},
    "get_imports":    {"permission": "read",    "risk": "low",    "approval": False},
    "find_usages":    {"permission": "read",    "risk": "low",    "approval": False},
    # G15/G26: LSP tools
    "lsp":                   {"permission": "read",    "risk": "low",    "approval": False},
    "lsp_format":            {"permission": "write",   "risk": "medium", "approval": False},
    "lsp_rename":            {"permission": "write",   "risk": "high",   "approval": True},
    # Escrita local — workspace-scoped
    "write_file":     {"permission": "write",   "risk": "medium", "approval": False},
    "append_file":    {"permission": "write",   "risk": "medium", "approval": False},
    "patch":          {"permission": "write",   "risk": "medium", "approval": False},
    "create_dir":     {"permission": "write",   "risk": "low",    "approval": False},
    "move_file":      {"permission": "write",   "risk": "medium", "approval": False},
    "delete_file":    {"permission": "write",   "risk": "high",   "approval": True},
    "skill_manage":   {"permission": "write",   "risk": "low",    "approval": False},
    "app_factory_init": {"permission": "write", "risk": "low",    "approval": False},
    # Plano 043 consolidou os nove kanban_* em kanban_read/kanban_write; as
    # entradas antigas eram órfãs e kanban_write caía no fallback read/low.
    "kanban_write":   {"permission": "write",   "risk": "low",    "approval": False},
    # cronjob run executa o comando do job: o gate real é o da tool interna
    # (run_command/execute_code), aplicado pela chamada governada (T01).
    "cronjob":        {"permission": "execute", "risk": "high",   "approval": False},
    # Execução de código — isolada mas com efeitos
    "execute_code":   {"permission": "execute", "risk": "medium", "approval": False},
    "run_command":    {"permission": "execute", "risk": "high",   "approval": True},
    "clarify":        {"permission": "execute", "risk": "low",    "approval": False},
    "delegate_task":  {"permission": "execute", "risk": "medium", "approval": False},
    "mixture_of_agents":{"permission":"execute","risk": "medium", "approval": False},
    "image_generate": {"permission": "execute", "risk": "low",    "approval": False},
    "text_to_speech": {"permission": "execute", "risk": "low",    "approval": False},
    "vision_analyze": {"permission": "execute", "risk": "low",    "approval": False},
    "video_analyze":  {"permission": "execute", "risk": "low",    "approval": False},
    # Rede
    "web_search":     {"permission": "network", "risk": "low",    "approval": False},
    "web_fetch":      {"permission": "network", "risk": "low",    "approval": False},
    "http_request":   {"permission": "network", "risk": "medium", "approval": False},
    "browser_navigate":{"permission":"network", "risk": "medium", "approval": False},
    "browser_snapshot":{"permission":"network", "risk": "low",    "approval": False},
    "browser_click":  {"permission": "network", "risk": "medium", "approval": False},
    "browser_type":   {"permission": "network", "risk": "medium", "approval": False},
    "browser_scroll": {"permission": "network", "risk": "low",    "approval": False},
    "browser_back":   {"permission": "network", "risk": "low",    "approval": False},
    "browser_press":  {"permission": "network", "risk": "medium", "approval": False},
    "browser_console":{"permission": "network", "risk": "low",    "approval": False},
    "browser_get_images":{"permission":"network","risk": "low",   "approval": False},
    "browser_vision": {"permission": "network", "risk": "low",    "approval": False},
    "browser_dialog": {"permission": "network", "risk": "medium", "approval": False},
    "browser_cdp":    {"permission": "network", "risk": "high",   "approval": True},
    # mcp_list_servers só lê a config; mcp_list_tools inicia o servidor (mesmo
    # custo e mesmos modos de falha do mcp_call), mas não executa nenhuma tool.
    "sqlite_query":   {"permission": "read",    "risk": "low",    "approval": False},
    "mcp_list_servers": {"permission": "read",  "risk": "low",    "approval": False},
    "mcp_list_tools": {"permission": "network", "risk": "low",    "approval": False},
    "mcp_call":       {"permission": "network", "risk": "medium", "approval": False},
    # Canais do Bauer Gateway — outbound para humanos (outbox durável)
    "channel_send":   {"permission": "network", "risk": "medium", "approval": False},
    "channel_list":   {"permission": "read",    "risk": "low",    "approval": False},
    # Sprint 77: só registra o pedido; a admissão do /loop passa pelo Kernel.
    "iniciar_trabalho_autonomo": {"permission": "read", "risk": "low", "approval": False},
    "send_message":   {"permission": "network", "risk": "medium", "approval": False},
    "transcribe_audio": {"permission": "network", "risk": "low",  "approval": False},
    # Redes sociais (Postiz) — publicação é pública e praticamente irreversível
    "social_list_channels": {"permission": "network", "risk": "low",  "approval": False},
    "social_post":          {"permission": "network", "risk": "high", "approval": True},
}

# Per-tool hard timeout in seconds (enforced via ThreadPoolExecutor).
# 0 = no timeout. Pulled from tools.yaml `timeout_seconds` key if present,
# otherwise defaults below are used.
_TOOL_TIMEOUTS: dict[str, int] = {
    # Execution tools — cap to avoid runaway processes
    "execute_code":   120,
    "run_command":    120,
    "delegate_task":  600,
    "mixture_of_agents": 300,
    # Network tools — prevent hung connections
    "web_fetch":       60,
    "web_search":      30,
    "http_request":    60,
    "browser_navigate": 60,
    "browser_snapshot": 30,
    "browser_click":    30,
    "browser_type":     30,
    "sqlite_query":     30,
    "mcp_list_tools":   60,
    "mcp_call":         60,
    # IO tools
    "image_generate": 120,
    "text_to_speech":  90,
    "vision_analyze":  60,
    "video_analyze":  180,
    "transcribe_audio": 150,
    "send_message":    60,
    # Default for everything else (0 = no timeout)
}

# Python cannot safely kill a running thread. A persistent, bounded executor
# lets a timed-out caller return immediately while keeping at most this many
# non-browser workers alive (and never accumulating an unbounded queue).
_TIMED_TOOL_WORKER_LIMIT = 4
_TIMED_TOOL_EXECUTOR = ThreadPoolExecutor(
    max_workers=_TIMED_TOOL_WORKER_LIMIT, thread_name_prefix="bauer-tool-timeout"
)
_TIMED_TOOL_SLOTS = threading.BoundedSemaphore(_TIMED_TOOL_WORKER_LIMIT)

def _load_tool_timeouts_from_yaml() -> None:
    """Override _TOOL_TIMEOUTS from tools.yaml timeout_seconds keys (if present)."""
    try:
        from pathlib import Path as _Path
        import yaml as _yaml
        _p = _Path(__file__).parent.parent / "tools.yaml"
        if not _p.exists():
            return
        data = _yaml.safe_load(_p.read_text())
        for tool_name, cfg in (data.get("tools") or {}).items():
            if isinstance(cfg, dict) and "timeout_seconds" in cfg:
                _TOOL_TIMEOUTS[tool_name] = int(cfg["timeout_seconds"])
    except Exception:
        pass  # Never crash on config load

try:
    _load_tool_timeouts_from_yaml()
except Exception:
    pass

_TOOL_CONTEXTS = ("supervisor", "orchestrator", "chat", "worker")
_TOOL_CONTEXT_ALIASES = {
    "": "supervisor",
    "default": "supervisor",
    "operator": "supervisor",
    "agent": "orchestrator",
    "dag": "orchestrator",
    "durable-worker": "worker",
}

# P4: limites de I/O movidos para tools/base.py (compartilhados com FsToolsMixin).
# Re-importados aqui — usados nos schemas do __init__ e por testes que fazem
# `from bauer.tool_router import _MAX_SEARCH_RESULTS`.
from .tools.base import (  # noqa: E402
    _DEFAULT_READ_LINES,
    _MAX_SEARCH_RESULTS,
)

# G18.4: padrões de nomes de modelos multimodais conhecidos (capability check
# das tools de visão). Lista generosa; é só um HINT — configurar
# auxiliary.vision_model sempre bypassa a checagem.

def _normalize_tool_context(value: str | None) -> str:
    raw = (value if value is not None else os.environ.get("BAUER_TOOL_CONTEXT", "supervisor"))
    context = _TOOL_CONTEXT_ALIASES.get(str(raw).strip().lower(), str(raw).strip().lower())
    return context if context in _TOOL_CONTEXTS else "supervisor"

class ToolRouter(
    BrowserToolsMixin,
    CodeIntelToolsMixin,
    CronjobToolsMixin,
    ExecToolsMixin,
    FactoryToolsMixin,
    FsToolsMixin,
    KanbanToolsMixin,
    McpToolsMixin,
    MediaToolsMixin,
    MemoryToolsMixin,
    MessagingToolsMixin,
    MiscToolsMixin,
    SessionToolsMixin,
    SkillsToolsMixin,
    SqliteToolsMixin,
    UtilityToolsMixin,
    WebToolsMixin,
):
    """Roteador central do Tool Bridge.

    Uso:
        router = ToolRouter(workspace=Path("workspace"))
        result = router.execute('{"action": "list_dir", "args": {"path": "."}}')

    P4: tools por categoria vivem em mixins (bauer/tools/*.py) herdados aqui.

    ``restricted_builtin_only`` exige allowlist explícita e autorização pela
    policy, dispensa extensões e hooks e grava somente metadados. O caller
    escolhe as operações permitidas ao definir a allowlist.
    """

    # `_runtime_session_id`/`_runtime_run_id` são properties (não atributos
    # simples): leem primeiro a ContextVar `_runtime_ids` (instalada pelo serve
    # por turno via `set_runtime_ids`), caindo para o valor passado no
    # construtor quando nenhum turno instalou a ContextVar (CLI e outros
    # callers diretos, que não usam set_runtime_ids). Ver comentário da
    # ContextVar acima — evita a corrida de sobrescrever a instância
    # compartilhada entre turnos concorrentes.
    @property
    def _runtime_session_id(self) -> "str | None":
        ids = get_runtime_ids()
        if ids is not None:
            return ids[0]
        return self.__dict__.get("_runtime_session_id_default")

    @_runtime_session_id.setter
    def _runtime_session_id(self, value: "str | None") -> None:
        self.__dict__["_runtime_session_id_default"] = value

    @property
    def _runtime_run_id(self) -> "str | None":
        ids = get_runtime_ids()
        if ids is not None:
            return ids[1]
        return self.__dict__.get("_runtime_run_id_default")

    @_runtime_run_id.setter
    def _runtime_run_id(self, value: "str | None") -> None:
        self.__dict__["_runtime_run_id_default"] = value

    def __init__(
        self,
        workspace: str | Path = "workspace",
        shell_runner=None,
        web_enabled: bool = False,
        web_config=None,
        llm_client=None,
        vision_client=None,
        model_name: str = "",
        dry_run: bool = False,
        max_tool_calls: int | None = 0,
        max_retries: int = 3,
        audit_enabled: bool = True,
        session_id: str = "",
        run_id: str = "",
        tool_context: str | None = None,
        tool_policy_path: str | Path | None = None,
        tool_allowlist: "list[str] | set[str] | None" = None,
        policy_enabled: bool = False,
        policy_rules_path: str | Path | None = None,
        policy_root: str | Path = "memory/runtime",
        postiz_api_key: str = "",
        postiz_api_url: str = "",
        mcp_config=None,
        event_bus=None,
        audit_logs_dir: str | Path | None = None,
        restricted_builtin_only: bool = False,
    ):
        self.workspace = Path(workspace).resolve()
        self._postiz_api_key = postiz_api_key
        self._postiz_api_url = postiz_api_url or "https://api.postiz.com"
        # Seção `mcp` do config.yaml. Antes NÃO existia como parâmetro: o único
        # lugar do código que atribuía `_mcp_config` era o probe do `bauer
        # doctor` (cli.py). Ou seja, `mcp.servers` no config.yaml aparecia no
        # diagnóstico e era INVISÍVEL para o agente em todos os caminhos reais
        # (serve, run, agent) — só `MCP_SERVER_<NOME>` no ambiente funcionava.
        # Medido no Beelink: com 2 servidores configurados e `ok` no doctor, a
        # tool respondia "Nenhum servidor MCP configurado".
        self._mcp_config = mcp_config
        # Modo "toolset enxuto": quando não-vazio, SÓ estas tools são expostas
        # (schema OpenAI, system prompt, parsing do bridge) e executáveis. Encolhe
        # o prompt drasticamente — essencial para modelos locais (Ollama/CPU) onde
        # avaliar ~14k tokens das 79 tools leva ~100s. Vazio/None = todas as tools.
        self._tool_allowlist: set[str] = set(tool_allowlist or ())
        self._restricted_builtin_only = restricted_builtin_only
        if restricted_builtin_only and not self._tool_allowlist:
            raise ValueError("restricted builtin mode requires an explicit tool allowlist")
        # Guardado como atributo: a tool `process` (start) valida o comando com
        # o MESMO gate do run_command (allowlist/denylist/safe_mode) via
        # shell_runner.validate() — sem runner, process start é negado.
        self._shell_runner = shell_runner
        self._llm_client = llm_client  # cliente LLM opcional (vision_analyze, delegate_task)
        self._model_name = model_name  # nome do modelo configurado (para delegate_task)
        # G18.4: cliente multimodal dedicado (auxiliary.vision_model). As tools de
        # visão usam ele se presente; senão caem no _llm_client principal.
        self._vision_client = vision_client
        self._dry_run = dry_run          # SAFETY-002: simula execução sem side effects
        # /loop autônomo: callback opcional (str,str)->"once"|"session"|"always"|"deny"
        # setado/resetado pelo handler do /loop; None preserva o comportamento
        # atual (yolo=False, sem auto-aprovação) em todos os outros fluxos.
        self._approval_callback = None
        # LIMITS-001: teto de chamadas por sessão. 0/None = sem limite (sprint
        # 80): o contador nunca é zerado entre turnos, então um teto fixo
        # derrubava sessões longas de canal/serve depois de N chamadas somadas.
        self._max_tool_calls = max_tool_calls or None
        self._max_retries = max_retries        # LIMITS-001: max tentativas por tool
        self._tool_call_count = 0              # contador redefenido por sessão
        self.tool_context = _normalize_tool_context(tool_context)
        self._tool_policy = load_tool_policy(self.workspace, explicit_path=tool_policy_path)
        self._policy_enabled = policy_enabled
        # Modo de enforcement quando policy_enabled: "enforce" (ask BLOQUEIA e
        # cria approval pendente — semântica original) ou "audit" (ask PASSA com
        # registro de auto-aprovação; deny continua bloqueando). O serve local
        # usa "audit" por padrão para ter trilha sem travar o shell do operador;
        # ver server.py. Default "enforce" preserva o comportamento de quem liga
        # policy_enabled diretamente.
        self._policy_mode = "enforce"
        self._capability_approval_summaries: dict = {}
        # O serve em modo enforce mantém a própria tool call bloqueada até a
        # decisão humana. Fora dele, preservamos a semântica histórica: a
        # chamada falha imediatamente com um ToolError que o caller decide
        # como apresentar.
        self._wait_for_policy_approval = False
        self._policy_rules_path = policy_rules_path
        self._policy_root = Path(policy_root)
        self._runtime_session_id = session_id or None
        self._runtime_run_id = run_id or None
        self._event_bus = event_bus
        if self._event_bus is None:
            try:
                from .core.events import EventBus

                event_root = self._policy_root if restricted_builtin_only else self.workspace.parent / "runtime"
                self._event_bus = EventBus(root=event_root)
            except Exception as exc:
                if restricted_builtin_only:
                    raise ToolError("restricted builtin audit unavailable") from exc
                self._event_bus = None
        # SEG-3: audit logger
        if audit_enabled:
            from .audit_logger import AuditLogger
            if audit_logs_dir is not None and not isinstance(audit_logs_dir, (str, Path)):
                raise ValueError("audit_logs_dir must be a filesystem path")
            logs_dir = Path(audit_logs_dir) if audit_logs_dir is not None else Path(workspace).resolve().parent / "logs"
            self._audit: "AuditLogger | None" = AuditLogger(logs_dir, session_id)
        else:
            self._audit = None
        self._recent_messages: list[dict] = []  # G4: context for LLM approval
        # G17.1: dedup anti-loop de read_file — resolved_path → {key, mtime, hits}
        self._read_tracker: dict[str, dict] = {}
        # G17.2: read-before-write — paths (resolvidos) já lidos nesta sessão
        self._read_paths: set[str] = set()
        self._tools: dict[str, dict] = {
            "list_dir": {
                "fn": self._list_dir,
                "description": "Lista conteudo de diretorio dentro do workspace.",
                "args": {"path": "str — caminho relativo ao workspace (default: '.')"},
            },
            "read_file": {
                "fn": self._read_file,
                "description": (
                    "Le arquivo de texto com numeracao de linha e paginacao. "
                    "Use offset+limit para ler trechos de arquivos grandes."
                ),
                "args": {
                    "path": "str — caminho relativo ao workspace (obrigatorio)",
                    "offset": "int — linha inicial 1-indexed (default: 1)",
                    "limit": f"int — numero de linhas a ler (default: {_DEFAULT_READ_LINES})",
                },
            },
            "write_file": {
                "fn": self._write_file,
                "description": "Grava arquivo. overwrite=false por padrao.",
                "args": {
                    "path": "str — caminho relativo ao workspace (obrigatorio)",
                    "content": "str — conteudo do arquivo (obrigatorio)",
                    "overwrite": "bool — se true, sobrescreve arquivo existente (default: false)",
                },
            },
            "search_text": {
                "fn": self._search_text,
                "description": f"Busca padrao (case-insensitive) em arquivos. Max {_MAX_SEARCH_RESULTS} resultados.",
                "args": {
                    "path": "str — arquivo ou diretorio (default: '.')",
                    "pattern": "str — texto a buscar (obrigatorio)",
                },
            },
        }
        # ── Tools de arquivo avançadas ─────────────────────────────────────
        self._tools["create_dir"] = {
            "fn": self._create_dir,
            "description": "Cria diretorio (e pais) dentro do workspace.",
            "args": {"path": "str — caminho relativo ao workspace (obrigatorio)"},
        }
        self._tools["delete_file"] = {
            "fn": self._delete_file,
            "description": "Remove arquivo do workspace. Nao remove diretorios.",
            "args": {
                "path": "str — caminho relativo ao workspace (obrigatorio)",
                "confirm": "bool — deve ser true para confirmar exclusao (default: false)",
            },
        }
        self._tools["append_file"] = {
            "fn": self._append_file,
            "description": "Acrescenta texto ao final de um arquivo (cria se nao existir).",
            "args": {
                "path": "str — caminho relativo ao workspace (obrigatorio)",
                "content": "str — conteudo a acrescentar (obrigatorio)",
            },
        }
        self._tools["move_file"] = {
            "fn": self._move_file,
            "description": "Move ou renomeia arquivo dentro do workspace.",
            "args": {
                "src": "str — caminho de origem (obrigatorio)",
                "dst": "str — caminho de destino (obrigatorio)",
                "overwrite": "bool — sobrescreve destino se existir (default: false)",
            },
        }
        self._tools["diff_files"] = {
            "fn": self._diff_files,
            "description": "Mostra diff unificado entre dois arquivos do workspace.",
            "args": {
                "path_a": "str — primeiro arquivo (obrigatorio)",
                "path_b": "str — segundo arquivo (obrigatorio)",
                "context_lines": "int — linhas de contexto (default: 3)",
            },
        }

        # ── Tools de busca ─────────────────────────────────────────────────
        self._tools["glob_files"] = {
            "fn": self._glob_files,
            "description": "Encontra arquivos por padrao glob dentro do workspace.",
            "args": {
                "pattern": "str — padrao glob (ex: '**/*.py', 'src/*.ts') (obrigatorio)",
                "path": "str — subdiretorio base (default: '.')",
            },
        }
        self._tools["regex_search"] = {
            "fn": self._regex_search,
            "description": "Busca com regex em arquivos. Suporta flags: i (case-insensitive), m (multiline), s (dotall).",
            "args": {
                "pattern": "str — expressao regular (obrigatorio)",
                "path": "str — arquivo ou diretorio (default: '.')",
                "flags": "str — combinacao de i/m/s (default: '')",
            },
        }

        # ── Tools de utilidade ─────────────────────────────────────────────
        self._tools["calculate"] = {
            "fn": self._calculate,
            "description": "Avalia expressao matematica segura. Suporta +,-,*,/,**,%, abs, round, min, max, sum.",
            "args": {"expression": "str — expressao matematica (ex: '2 ** 10 + sqrt(144)') (obrigatorio)"},
        }
        self._tools["datetime_now"] = {
            "fn": self._datetime_now,
            "description": "Retorna data e hora atual.",
            "args": {
                "format": "str — 'iso' | 'br' | 'us' | 'timestamp' (default: 'iso')",
                "tz": "str — 'utc' ou 'local' (default: 'utc')",
            },
        }
        self._tools["json_query"] = {
            "fn": self._json_query,
            "description": "Parseia JSON e consulta por path simples (ex: '.users[0].name').",
            "args": {
                "data": "str — JSON string ou caminho de arquivo relativo ao workspace (obrigatorio)",
                "query": "str — path no formato '.chave.sub[0]' (obrigatorio)",
            },
        }
        self._tools["encode_decode"] = {
            "fn": self._encode_decode,
            "description": "Codifica/decodifica texto: base64_encode, base64_decode, url_encode, url_decode, hex_encode, hex_decode.",
            "args": {
                "input": "str — texto ou bytes (obrigatorio)",
                "operation": "str — uma de: base64_encode, base64_decode, url_encode, url_decode, hex_encode, hex_decode (obrigatorio)",
            },
        }

        # ── Tool patch — edição cirúrgica de arquivo ───────────────────────
        self._tools["patch"] = {
            "fn": self._patch_file,
            "description": (
                "Edita arquivo substituindo old_string por new_string. "
                "Falha se old_string nao for encontrado ou houver mais de uma ocorrencia."
            ),
            "args": {
                "path": "str — caminho relativo ao workspace (obrigatorio)",
                "old_string": "str — trecho exato a substituir (obrigatorio)",
                "new_string": "str — novo trecho (default: '' para apagar)",
            },
        }

        # ── Tool todo — lista de tarefas da sessão ─────────────────────────
        self._todo_items: list[dict] = []   # [{id, text, done}]
        self._todo_next_id: int = 1
        self._tools["todo"] = {
            "fn": self._todo,
            "description": (
                "Gerencia lista de tarefas da sessao. "
                "Acoes: add, list, done, remove, clear."
            ),
            "args": {
                "action": "str — add | list | done | remove | clear (obrigatorio)",
                "text": "str — texto da tarefa (obrigatorio para add)",
                "id": "int — ID da tarefa (obrigatorio para done/remove)",
            },
        }

        # ── Tool memory — key-value persistente entre sessões ──────────────
        self._tools["memory"] = {
            "fn": self._memory,
            "description": (
                "Armazena e recupera informacoes entre sessoes. "
                "Acoes: set, get, list, delete."
            ),
            "args": {
                "action": "str — set | get | list | delete (obrigatorio)",
                "key": "str — chave (obrigatorio para set/get/delete)",
                "value": "str — valor a armazenar (obrigatorio para set)",
            },
        }

        # ── Tool execute_code — sandbox Python via subprocess ──────────────
        self._tools["execute_code"] = {
            "fn": self._execute_code,
            "description": (
                "Executa codigo Python em subprocesso isolado. "
                "Captura stdout e stderr. Timeout configuravel."
            ),
            "args": {
                "code": "str — codigo Python a executar (obrigatorio)",
                "timeout": "int — timeout em segundos (default: 30, max: 120)",
            },
        }

        # ── Tool clarify — agente pergunta ao usuário ──────────────────────
        self._tools["clarify"] = {
            "fn": self._clarify,
            "description": (
                "Faz uma pergunta ao usuario e retorna a resposta. "
                "Suporta multipla escolha via choices."
            ),
            "args": {
                "question": "str — pergunta ao usuario (obrigatorio)",
                "choices": "str — opcoes separadas por | (opcional, ex: 'sim|nao|cancelar')",
            },
        }

        # ── Tool delegate_task — sub-agente ────────────────────────────────
        self._tools["delegate_task"] = {
            "fn": self._delegate_task,
            "description": (
                "Delega uma subtarefa a um sub-agente e retorna o resultado. "
                "Se 'agent_name' for fornecido e o agente tiver URL configurada no "
                "registry, dispatcha via HTTP para aquela instância bauer serve remota. "
                "Sem agent_name, executa localmente no mesmo processo."
            ),
            "args": {
                "task": "str — descricao completa da tarefa a delegar (obrigatorio)",
                "context": "str — contexto adicional para o sub-agente (opcional)",
                "agent_name": "str — nome do agente no registry (opcional; sem este campo, executa local)",
                "timeout": "int — timeout em segundos (default: 120, max: 600)",
            },
        }

        # ── Tool vision_analyze — análise de imagem ─────────────────────────
        self._tools["vision_analyze"] = {
            "fn": self._vision_analyze,
            "description": (
                "Analisa imagem (URL ou path local) usando modelo de visao. "
                "Requer provider com suporte multimodal (GPT-4o, Claude 3, Gemini)."
            ),
            "args": {
                "image": "str — URL https:// ou caminho relativo ao workspace (obrigatorio)",
                "query": "str — pergunta ou instrucao sobre a imagem (obrigatorio)",
            },
        }

        # ── Tool cronjob — tarefas agendadas ───────────────────────────────
        self._tools["cronjob"] = {
            "fn": self._cronjob,
            "description": (
                "Cria e gerencia tarefas agendadas persistentes. Para o Bauer fazer algo na hora marcada "
                "(ex.: 'todo dia às 9h resuma as notícias'), use create com 'prompt'. "
                "Acoes: create, list, delete, run, pause, resume."
            ),
            "args": {
                "action": "str — create | list | delete | run | pause | resume (obrigatorio)",
                "name": "str — nome unico do job (obrigatorio para create/delete/run/pause/resume)",
                "prompt": "str — o que o Bauer deve fazer a cada execucao, em texto completo (recomendado)",
                "project": "str — nome do projeto. Se o usuario disser 'sem projeto', envie 'nenhum'; omitido = projeto atual (so com prompt)",
                "command": "str — alternativa a prompt: codigo Python ou shell, que so roda com action=run",
                "schedule": (
                    "str — quando executar: 'every 30m' | 'every 2h' | 'every 1d' | "
                    "'daily 09:00' | 'weekly mon,fri 18:30' | 'at 2027-01-31T10:00' | "
                    "'cron: */5 * * * *' (obrigatorio para create; hora local)"
                ),
                "mode": "str — python | shell (default: python)",
            },
        }

        # ── Tool session_search — busca em memória e histórico ──────────────
        self._tools["session_search"] = {
            "fn": self._session_search,
            "description": (
                "Busca texto em memória persistente e histórico de sessões. "
                "Acoes: search(query), recent(n)."
            ),
            "args": {
                "action": "str — search | recent (obrigatorio)",
                "query": "str — texto ou regex a buscar (obrigatorio para search)",
                "source": "str — memory | sessions | all (default: all)",
                "n": "int — numero de entradas recentes (default: 10, para recent)",
            },
        }

        # ── Tool mixture_of_agents — múltiplos LLMs em paralelo ────────────
        self._tools["mixture_of_agents"] = {
            "fn": self._mixture_of_agents,
            "description": (
                "Consulta multiplos agentes em paralelo e sintetiza as respostas. "
                "Cada agente recebe uma perspectiva diferente do problema."
            ),
            "args": {
                "query": "str — problema ou pergunta a ser respondida (obrigatorio)",
                "perspectives": (
                    "str — perspectivas separadas por | "
                    "(default: 'analitico|critico|criativo|pragmatico')"
                ),
                "synthesize": "bool — se true, faz passada final de sintese (default: true)",
            },
        }

        # ── Tool video_analyze — análise de vídeo ──────────────────────────
        self._tools["video_analyze"] = {
            "fn": self._video_analyze,
            "description": (
                "Analisa video por URL (providers nativos) ou arquivo local via frames-chave. "
                "Requer llm_client com suporte a visao."
            ),
            "args": {
                "video": "str — URL https:// ou caminho relativo ao workspace (obrigatorio)",
                "query": "str — pergunta ou instrucao sobre o video (obrigatorio)",
                "max_frames": "int — max frames a analisar para video local (default: 5, max: 20)",
            },
        }

        # ── Skills system ────────────────────────────────────────────────────
        self._tools["skill_manage"] = {
            "fn": self._skill_manage,
            "description": (
                "Gerencia skills (memorias procedurais persistentes): create, update, delete. "
                "Skills sao procedimentos reutilizaveis salvos em .bauer_skills.json."
            ),
            "args": {
                "action": "str — create | update | delete (obrigatorio)",
                "name": "str — nome unico da skill (obrigatorio)",
                "description": "str — descricao do que a skill faz (obrigatorio para create/update)",
                "content": "str — corpo da skill: passos, codigo, notas (obrigatorio para create/update)",
                "tags": "list[str] — tags para categorizar (opcional)",
            },
        }
        self._tools["skill_view"] = {
            "fn": self._skill_view,
            "description": (
                "Carrega e exibe o conteudo completo de uma skill pelo nome. "
                "Retorna descricao, conteudo, tags e metadados."
            ),
            "args": {
                "name": "str — nome exato da skill (obrigatorio)",
            },
        }
        self._tools["skills_list"] = {
            "fn": self._skills_list,
            "description": (
                "Lista todas as skills disponíveis com nomes, descricoes e tags. "
                "Suporta filtro por tag ou substring do nome."
            ),
            "args": {
                "filter": "str — substring para filtrar por nome ou tag (opcional)",
            },
        }

        # ── App Factory (Spec-Driven Development) ────────────────────────────
        self._tools["app_factory_init"] = {
            "fn": self._app_factory_init,
            "description": (
                "Inicia a governanca da App Factory num projeto NOVO: cria <path>/docs/ "
                "com os esqueletos dos 7 docs de planejamento (SPEC, ARCHITECTURE, "
                "BACKLOG, TASKS, DECISIONS, PROJECT_CONTEXT, PROGRESS) + docs de "
                "entrega + README/.env.example/CI, e fixa <path>/ como projeto ativo. "
                "Depois disso a escrita de codigo fica BLOQUEADA ate os 7 docs "
                "estarem preenchidos. Cada ideia vive na SUA pasta: nunca reutilize "
                "a pasta de outro projeto — init em pasta ja governada por outra "
                "ideia (ou com projeto completo) e recusado."
            ),
            "args": {
                "idea": "str — descricao da ideia/aplicacao (obrigatorio)",
                "path": (
                    "str — pasta do NOVO projeto (OBRIGATORIO): nome DA IDEIA DO "
                    "USUARIO em kebab-case, DERIVADO da ideia descrita neste chat "
                    "(ex.: ideia 'gestor de estoque' -> path 'gestor-de-estoque'). "
                    "NUNCA copie o nome do exemplo — use a ideia real do usuario. "
                    "Nunca '.' nem a raiz do workspace."
                ),
                "stack": "str — stack preferida, ex: FastAPI+React (opcional)",
                "overwrite": "bool — descartar esqueleto de OUTRA ideia na mesma pasta (opcional, default false; projeto completo nunca e sobrescrito)",
            },
        }
        self._tools["app_factory_status"] = {
            "fn": self._app_factory_status,
            "description": (
                "Mostra o estado da App Factory: gate atual (discovery/planning/"
                "implementation/delivery), docs de planejamento pendentes e o "
                "Delivery Score parcial."
            ),
            "args": {
                "path": "str — subdiretorio do projeto (opcional)",
            },
        }
        self._tools["app_factory_score"] = {
            "fn": self._app_factory_score,
            "description": (
                "Calcula o Delivery Score objetivo (0-10) da V1 a partir de sinais "
                "verificaveis: SPEC/ARCHITECTURE/BACKLOG preenchidos, README, "
                ".env.example, testes, seguranca, deploy, runbook."
            ),
            "args": {
                "path": "str — subdiretorio do projeto (opcional)",
            },
        }
        self._tools["verify_app"] = {
            "fn": self._verify_app,
            "description": (
                "Auto-verifica que o app GERADO realmente roda: detecta a stack "
                "(Node/Python/Go/Rust), instala deps, builda e roda testes/smoke, "
                "e reporta pass/fail com a cauda do erro. Use APÓS implementar uma "
                "fatia para confirmar que funciona (não só que os arquivos existem)."
            ),
            "args": {
                "path": "str — subdiretorio do projeto (opcional; default = projeto ativo da App Factory)",
                "install": "bool — instalar dependencias antes (opcional, default true)",
                "timeout": "int — timeout por passo em segundos (opcional, default 300)",
            },
        }

        # ── Process manager ──────────────────────────────────────────────────
        self._processes: dict[str, dict] = {}  # pid_str → {"proc": Popen, "label": str}
        self._tools["process"] = {
            "fn": self._process,
            "description": (
                "Gerencia processos em background: start (lanca), list (lista), "
                "poll (verifica status), log (stdout/stderr), kill (encerra), write (stdin). "
                "start aplica as MESMAS regras do run_command (allowlist/denylist/"
                "safe_mode) e nao aceita encadeamento shell (&&, ;, |, >)."
            ),
            "args": {
                "action": "str — start | list | poll | log | kill | write (obrigatorio)",
                "command": "str — comando a executar (obrigatorio para start; 1 processo, sem && ; | >)",
                "confirm": "bool — bypass safe_mode para risco medio no start (default: false)",
                "label": "str — nome amigavel do processo (opcional, para start)",
                "pid": "str — ID do processo retornado por start (obrigatorio para poll/log/kill/write)",
                "input": "str — texto a enviar para stdin (obrigatorio para write)",
                "max_lines": "int — maximo de linhas de log (default: 50)",
            },
        }

        # ── Geração de mídia ─────────────────────────────────────────────────
        self._tools["image_generate"] = {
            "fn": self._image_generate,
            "description": (
                "Gera imagem a partir de prompt de texto. Providers: openai "
                "(DALL-E), xai (grok-imagine-image, retorna URL publica) e "
                "openrouter (gemini image, retorna base64/arquivo). Sem provider "
                "explicito, escolhe pela API key disponivel no ambiente."
            ),
            "args": {
                "prompt": "str — descricao detalhada da imagem (obrigatorio)",
                "provider": "str — openai | xai | openrouter (default: auto por env key)",
                "model": "str — ex: dall-e-3, grok-imagine-image, google/gemini-2.5-flash-image",
                "size": "str — 1024x1024 | 1792x1024 | 1024x1792 (so openai; default: 1024x1024)",
                "quality": "str — standard | hd (so dall-e-3; default: standard)",
                "output_file": "str — caminho relativo para salvar a imagem no workspace (opcional)",
            },
        }
        self._tools["text_to_speech"] = {
            "fn": self._text_to_speech,
            "description": (
                "Converte texto em audio via OpenAI TTS API. "
                "Salva arquivo mp3 no workspace. Requer llm_client com OpenAI API."
            ),
            "args": {
                "text": "str — texto para converter (obrigatorio, max 4096 chars)",
                "output_file": "str — caminho relativo no workspace para salvar o mp3 (obrigatorio)",
                "voice": "str — alloy | echo | fable | onyx | nova | shimmer (default: alloy)",
                "model": "str — tts-1 | tts-1-hd (default: tts-1)",
            },
        }

        # ── Kanban board ─────────────────────────────────────────────────────
        self._tools["kanban_read"] = {
            "fn": self._kanban_read,
            "description": "Le tarefas do board Kanban — listar ou exibir detalhes de uma tarefa.",
            "args": {
                "mode": "str — 'list' ou 'show' (obrigatorio)",
                "task_id": "str — ID da tarefa (obrigatorio para mode=show)",
                "status": "str — filtro de status para mode=list (opcional)",
                "assignee": "str — filtro de responsavel para mode=list (opcional)",
                "priority": "str — filtro de prioridade para mode=list (opcional)",
            },
        }
        self._tools["kanban_write"] = {
            "fn": self._kanban_write,
            "description": (
                "Modifica o board Kanban — criar, completar, bloquear, desbloquear, "
                "enviar heartbeat, comentar ou linkar tarefas via 'action'."
            ),
            "args": {
                "action": "str — create | complete | block | unblock | heartbeat | comment | link (obrigatorio)",
                "task_id": "str — ID da tarefa (obrigatorio, exceto action=create/link)",
                "title": "str — titulo (action=create)",
                "description": "str — detalhes (action=create, opcional)",
                "assignee": "str — responsavel (action=create, opcional)",
                "priority": "str — low|medium|high|critical (action=create, opcional)",
                "parent_id": "str — tarefa pai (action=create para sub-tarefa, ou action=link)",
                "child_id": "str — tarefa filha (action=link, obrigatorio)",
                "result": "str — resumo do resultado (action=complete, opcional)",
                "reason": "str — motivo do bloqueio (action=block, obrigatorio)",
                "note": "str — nota de resolucao (action=unblock, opcional)",
                "progress": "str — descricao do progresso (action=heartbeat, obrigatorio)",
                "comment": "str — texto do comentario (action=comment, obrigatorio)",
                "author": "str — autor do comentario (action=comment, opcional)",
            },
        }

        # ── Browser automation (Playwright) ───────────────────────────────────
        self._browser_page = None   # playwright page ativa
        self._browser_ctx = None    # playwright browser context
        self._browser_pw = None     # playwright instance
        # G18: Playwright sync e thread-affine. Todas as browser tools rodam
        # SEMPRE nesta unica thread persistente — senao a pagina criada num
        # browser_navigate fica presa numa thread morta na call seguinte
        # (erro "cannot switch to a different thread which happens to have exited").
        self._browser_executor = None
        self._tools["browser_navigate"] = {
            "fn": self._browser_navigate,
            "description": "Abre uma URL num browser real (Playwright) — PESADO e lento. Use SO quando precisar interagir com a pagina (clicar, preencher, JS). Para apenas LER ou BUSCAR informacao, prefira web_search/web_fetch. Requer: pip install playwright && playwright install chromium.",
            "args": {
                "url": "str — URL completa com https:// (obrigatorio)",
                "wait_until": "str — load | domcontentloaded | networkidle (default: load)",
            },
        }
        self._tools["browser_snapshot"] = {
            "fn": self._browser_snapshot,
            "description": "Retorna arvore de acessibilidade da pagina atual como texto estruturado.",
            "args": {
                "include_hidden": "bool — incluir elementos ocultos (default: false)",
            },
        }
        self._tools["browser_click"] = {
            "fn": self._browser_click,
            "description": "Clica em elemento da pagina por seletor CSS ou texto visivel.",
            "args": {
                "selector": "str — seletor CSS, XPath ou texto (obrigatorio)",
                "by": "str — css | xpath | text | role (default: css)",
            },
        }
        self._tools["browser_type"] = {
            "fn": self._browser_type,
            "description": "Digita texto em campo de input identificado por seletor.",
            "args": {
                "selector": "str — seletor CSS do campo (obrigatorio)",
                "text": "str — texto a digitar (obrigatorio)",
                "clear_first": "bool — limpar campo antes de digitar (default: true)",
            },
        }
        self._tools["browser_scroll"] = {
            "fn": self._browser_scroll,
            "description": "Rola a pagina ou elemento especifico.",
            "args": {
                "direction": "str — up | down | top | bottom (default: down)",
                "amount": "int — pixels a rolar (default: 500)",
                "selector": "str — seletor do elemento a rolar (opcional, rola pagina se omitido)",
            },
        }
        self._tools["browser_back"] = {
            "fn": self._browser_back,
            "description": "Navega para pagina anterior no historico do browser.",
            "args": {},
        }
        self._tools["browser_press"] = {
            "fn": self._browser_press,
            "description": "Pressiona tecla(s) de teclado (Enter, Tab, Escape, ArrowDown, etc).",
            "args": {
                "key": "str — tecla ou combinacao (ex: 'Enter', 'Control+A') (obrigatorio)",
                "selector": "str — seletor do elemento foco (opcional, usa foco atual se omitido)",
            },
        }
        self._tools["browser_console"] = {
            "fn": self._browser_console,
            "description": "Retorna mensagens do console JavaScript e erros da pagina atual.",
            "args": {
                "max_lines": "int — maximo de linhas (default: 50)",
            },
        }
        self._tools["browser_get_images"] = {
            "fn": self._browser_get_images,
            "description": "Lista todas as imagens da pagina com URL e alt text.",
            "args": {
                "include_data_urls": "bool — incluir imagens data:// (default: false)",
            },
        }
        self._tools["browser_vision"] = {
            "fn": self._browser_vision,
            "description": "Captura screenshot da pagina e analisa com modelo de visao. Requer llm_client.",
            "args": {
                "query": "str — pergunta ou instrucao sobre o que analisar (obrigatorio)",
            },
        }
        self._tools["browser_dialog"] = {
            "fn": self._browser_dialog,
            "description": "Responde a dialogo JavaScript (alert/confirm/prompt) pendente.",
            "args": {
                "action": "str — accept | dismiss (default: accept)",
                "prompt_text": "str — texto para dialogo prompt (opcional)",
            },
        }
        self._tools["browser_cdp"] = {
            "fn": self._browser_cdp,
            "description": "Envia comando raw do Chrome DevTools Protocol (CDP). Uso avancado.",
            "args": {
                "method": "str — metodo CDP ex: 'Page.captureScreenshot' (obrigatorio)",
                "params": "dict — parametros do comando (opcional)",
            },
        }

        # ── Tool sqlite_query — leitura de banco SQLite ─────────────────────
        self._tools["sqlite_query"] = {
            "fn": self._sqlite_query,
            "description": (
                "Roda uma consulta SELECT em arquivo SQLite (.db/.sqlite) e devolve as "
                "linhas. Conexao SOMENTE LEITURA — o driver recusa escrita. Aceita "
                "apenas bancos dentro do workspace ou do diretorio do Bauer (~/.bauer), "
                "onde ficam sessions.db, event_bus.db, kanban.sqlite3 e decisions.db."
            ),
            "args": {
                "path": "str — caminho do arquivo SQLite (obrigatorio)",
                "sql": "str — consulta SELECT, com ? para parametros (obrigatorio)",
                "params": "list — valores dos ? na ordem (opcional)",
                "limit": f"int — maximo de linhas (default {_SQLITE_DEFAULT_ROWS})",
            },
        }

        # ── Tools MCP — descoberta (pull) + chamada ─────────────────────────
        self._tools["mcp_list_servers"] = {
            "fn": self._mcp_list_servers,
            "description": (
                "Lista os servidores MCP configurados (nome, comando, timeout) sem iniciar "
                "nenhum. Use ANTES de mcp_call quando nao souber quais servidores existem."
            ),
            "args": {},
        }

        self._tools["mcp_list_tools"] = {
            "fn": self._mcp_list_tools,
            "description": (
                "Lista as tools que um servidor MCP oferece, com os argumentos de cada uma. "
                "Use para descobrir o valor de 'tool' e o formato de 'arguments' do mcp_call."
            ),
            "args": {
                "server": "str — nome do servidor MCP configurado (obrigatorio)",
            },
        }

        self._tools["mcp_call"] = {
            "fn": self._mcp_call,
            "description": (
                "Chama uma tool em servidor MCP (Model Context Protocol) via stdio. "
                "Configure servidores em config.yaml: mcp.servers. Se nao souber o nome do "
                "servidor ou da tool, chame mcp_list_servers / mcp_list_tools antes."
            ),
            "args": {
                "server": "str — nome do servidor MCP configurado (obrigatorio)",
                "tool": "str — nome da tool a chamar no servidor (obrigatorio)",
                "arguments": "dict — argumentos da tool (obrigatorio)",
            },
        }

        # ── Tools de canal — Bauer Gateway (Telegram, Discord, webhook…) ────
        self._tools["channel_send"] = {
            "fn": self._channel_send,
            "description": (
                "Envia mensagem a um canal configurado do Bauer Gateway "
                "(telegram, discord, slack, webhook…). A mensagem entra no outbox "
                "duravel e e entregue pelo gateway (retry automatico). "
                "Use channel_list para ver os canais disponiveis."
            ),
            "args": {
                "channel": "str — nome do canal registrado (obrigatorio)",
                "text": "str — texto da mensagem (obrigatorio)",
            },
        }
        from .channel_autonomous_handoff import (
            TOOL_ARGS as _HANDOFF_ARGS,
            TOOL_DESCRIPTION as _HANDOFF_DESCRIPTION,
            TOOL_NAME as _HANDOFF_TOOL,
            request_handoff as _request_handoff,
        )
        self._tools[_HANDOFF_TOOL] = {
            "fn": _request_handoff,
            "description": _HANDOFF_DESCRIPTION,
            "args": dict(_HANDOFF_ARGS),
        }
        self._tools["channel_list"] = {
            "fn": self._channel_list,
            "description": "Lista os canais de notificacao configurados no Bauer Gateway.",
            "args": {},
        }
        self._tools["send_message"] = {
            "fn": self._send_message,
            "description": (
                "Envia mensagem diretamente a um chat de um canal vivo do gateway "
                "(telegram, discord). Entrega IMEDIATA quando o gateway esta rodando; "
                "senao enfileira no outbox. Suporta arquivo/imagem opcional via media_path."
            ),
            "args": {
                "channel": "str — 'telegram' ou 'discord' (obrigatorio)",
                "chat_id": "str — id do chat/usuario destino (obrigatorio)",
                "text": "str — texto da mensagem",
                "media_path": "str — caminho de arquivo local para anexar (opcional)",
            },
        }
        self._tools["transcribe_audio"] = {
            "fn": self._transcribe_audio,
            "description": (
                "Transcreve um arquivo de audio para texto (Whisper via Groq/OpenAI). "
                "Formatos: ogg, mp3, m4a, wav, webm, flac. Max 25MB."
            ),
            "args": {
                "path": "str — caminho do arquivo de audio (obrigatorio)",
            },
        }

        # ── Tools de redes sociais (Postiz) ─────────────────────────────────
        self._tools["social_list_channels"] = {
            "fn": self._social_list_channels,
            "description": (
                "Lista as contas/redes sociais conectadas na instancia Postiz "
                "(instagram, x, linkedin, tiktok, etc). Use antes de social_post "
                "para saber os IDs de canal disponiveis."
            ),
            "args": {},
        }
        self._tools["social_post"] = {
            "fn": self._social_post,
            "description": (
                "Publica ou agenda um post em uma ou mais redes sociais via Postiz. "
                "Acao PUBLICA e praticamente irreversivel — use social_list_channels "
                "primeiro para confirmar os IDs de canal certos. Para midia, prefira "
                "media_urls com uma URL PUBLICA (ex.: retorno de image_generate com "
                "provider=xai/openrouter) — media_paths reenvia pro storage do "
                "proprio Postiz, que em instancia self-hosted sem storage publico "
                "devolve URL localhost e plataformas como Instagram rejeitam."
            ),
            "args": {
                "content": "str — texto do post (obrigatorio)",
                "channels": "list[str] — IDs de integracao do Postiz (obrigatorio)",
                "media_urls": "list[str] — URLs publicas de midia ja hospedada (preferido)",
                "media_paths": "list[str] — arquivos locais (imagem/video); sobe pro storage do Postiz",
                "schedule_at": "str — data/hora ISO 8601 (opcional; default: agora)",
                "post_type": "str — 'schedule' ou 'draft' (default: 'schedule')",
                "settings": (
                    "dict — settings especificos da plataforma (opcional). "
                    "Instagram exige {'post_type': 'post'|'story'} — aplicado "
                    "automaticamente se omitido."
                ),
            },
        }

        if shell_runner is not None:
            self._tools["run_command"] = {
                "fn": self._make_run_command(shell_runner),
                "description": "Executa comando shell controlado (allowlist + denylist + safe_mode). Use background=true para processos longos (servidores, watch).",
                "args": {
                    "command": "str — linha de comando (obrigatorio)",
                    "confirm": "bool — bypass safe_mode para risco medio (default: false)",
                    "background": "bool — roda destacado e retorna PID; acompanhe via tool process (default: false)",
                },
            }

        if web_enabled:
            from .web.dispatcher import WebDispatcher
            self._web = WebDispatcher(web_config)

            self._tools["web_search"] = {
                "fn": self._web_search,
                "description": "PRIMEIRA ESCOLHA para buscar qualquer informacao/fato na web (noticias, datas, precos, documentacao). Rapido e leve — uma chamada resolve. Use web_fetch para ler uma URL especifica. NAO use browser_navigate para buscar fatos.",
                "args": {
                    "query": "str — termo de pesquisa (obrigatorio)",
                    "max_results": "int — maximo de resultados (default: 5, max: 10)",
                },
            }
            self._tools["web_fetch"] = {
                "fn": self._web_fetch,
                "description": "Busca o conteudo de uma URL e retorna como texto.",
                "args": {
                    "url": "str — URL completa (obrigatorio, com https://)",
                    "max_chars": "int — maximo de caracteres (default: 5000)",
                },
            }
            self._tools["http_request"] = {
                "fn": self._http_request,
                "description": "Realiza requisicao HTTP (GET/POST/PUT/PATCH/DELETE) com headers e body customizados.",
                "args": {
                    "url": "str — URL completa (obrigatorio)",
                    "method": "str — GET | POST | PUT | PATCH | DELETE (default: GET)",
                    "headers": "dict — headers adicionais (default: {})",
                    "body": "str | dict — corpo da requisicao (opcional, para POST/PUT/PATCH)",
                    "max_chars": "int — limite do corpo da resposta (default: 5000)",
                },
            }

        # ── G7: Code Intelligence Light ────────────────────────────────────────
        self._tools["code_symbols"] = {
            "fn": self._code_symbols,
            "description": "Lista simbolos (funcoes, classes, variaveis top-level) de um arquivo Python via AST.",
            "args": {
                "file": "str — caminho do arquivo .py relativo ao workspace (obrigatorio)",
            },
        }
        self._tools["find_definition"] = {
            "fn": self._find_definition,
            "description": "Encontra onde uma funcao ou classe e definida no workspace (busca AST/grep).",
            "args": {
                "symbol": "str — nome da funcao ou classe (obrigatorio)",
                "workspace": "str — diretorio de busca (default: '.')",
            },
        }
        self._tools["get_imports"] = {
            "fn": self._get_imports,
            "description": "Lista todos os imports de um arquivo Python.",
            "args": {
                "file": "str — caminho do arquivo .py relativo ao workspace (obrigatorio)",
            },
        }
        self._tools["find_usages"] = {
            "fn": self._find_usages,
            "description": "Encontra onde um simbolo e usado no workspace (busca grep, multi-linguagem).",
            "args": {
                "symbol": "str — nome do simbolo (obrigatorio)",
                "workspace": "str — diretorio de busca (default: '.')",
                "file_pattern": "str — glob de extensoes (default: '*.py')",
            },
        }

        # ── G15: LSP Tools ─────────────────────────────────────────────────────
        self._tools["lsp"] = {
            "fn": self._lsp,
            "description": (
                "Consulta o servidor LSP (hover, definicoes, referencias, "
                "diagnosticos, simbolos do workspace, autocompletar, acoes de "
                "codigo) via 'action'."
            ),
            "args": {
                "action": "str — um de: hover, definitions, references, diagnostics, workspace_symbols, completion, code_actions",
                "file": "str — caminho do arquivo (nao usado para action=workspace_symbols)",
                "line": "int — linha 0-indexed (nao usado para workspace_symbols/code_actions)",
                "character": "int — coluna 0-indexed (nao usado para workspace_symbols/code_actions)",
                "query": "str — texto de busca (somente action=workspace_symbols)",
                "start_line": "int — linha inicial do intervalo (somente action=code_actions)",
                "start_char": "int — coluna inicial (somente action=code_actions)",
                "end_line": "int — linha final (somente action=code_actions)",
                "end_char": "int — coluna final (somente action=code_actions)",
            },
        }
        self._tools["lsp_format"] = {
            "fn": self._lsp_format,
            "description": "Formata o arquivo usando o formatter do servidor LSP (textDocument/formatting).",
            "args": {
                "file": "str — caminho do arquivo a formatar",
                "tab_size": "int — tamanho do tab (padrão 4)",
                "insert_spaces": "bool — usar espaços ao invés de tabs (padrão true)",
            },
        }
        self._tools["lsp_rename"] = {
            "fn": self._lsp_rename,
            "description": "Renomeia um símbolo em todo o workspace via LSP (textDocument/rename).",
            "args": {
                "file": "str — caminho do arquivo onde o símbolo está",
                "line": "int — linha do símbolo (0-indexed)",
                "character": "int — coluna do símbolo (0-indexed)",
                "new_name": "str — novo nome para o símbolo",
            },
        }

    # --- API pública -----------------------------------------------------------

    def _is_tool_allowed_in_context(self, name: str, context: str | None = None) -> bool:
        # Toolset enxuto tem prioridade: fora do allowlist = indisponível em
        # qualquer contexto (não aparece no schema/prompt nem executa).
        if self._tool_allowlist and name not in self._tool_allowlist:
            return False
        if name == "iniciar_trabalho_autonomo":
            # Sprint 77: só dentro de um turno de conversa privada do Telegram.
            from .channel_autonomous_handoff import handoff_available
            if not handoff_available():
                return False
        context = _normalize_tool_context(context or self.tool_context)
        if name in _CAPABILITY_TOOLS and name in self._tools:
            # Agno capability actions exist only on routers whose agent was
            # explicitly granted them (plano 057): that grant is the allowlist.
            # An operator can still deny the name per context in tool_policy.
            rule = self._tool_policy.contexts.get(context) or self._tool_policy.contexts.get("supervisor")
            return rule is None or name not in rule.deny
        return self._tool_policy.allows(context, name)

    def _allowed_contexts_for_tool(self, name: str) -> list[str]:
        return self._tool_policy.allowed_contexts(name)

    def _record_tool_denied(self, name: str, args: dict) -> None:
        if getattr(self, "_restricted_builtin_only", False):
            self._publish_tool_event("tool.denied", name, {}, status="denied")
            return
        # O deny ia SÓ para o KanbanStore. Informação preservada, sink errado:
        # quem audita um run lê o EventBus (é dele que saem AuditLog e
        # RunTraceStore), e ali a recusa simplesmente não existia. Justamente o
        # evento que mais importa numa auditoria — o que o agente tentou e não
        # pôde — era o único fora da trilha.
        from .core.events.emit import emitir

        emitir(self._event_bus, "tool.denied", tool_name=name, status="denied",
               run_id=os.environ.get("BAUER_KANBAN_RUN_ID") or None,
               message=f"tool '{name}' negada no contexto '{self.tool_context}'",
               data={"context": self.tool_context,
                     "arg_keys": sorted(str(k) for k in args.keys())})

        task_id = (
            os.environ.get("BAUER_KANBAN_TASK")
            or str(args.get("task_id") or args.get("id") or "000")
        )
        run_id = os.environ.get("BAUER_KANBAN_RUN_ID", "")
        claim_id = os.environ.get("BAUER_KANBAN_CLAIM_ID", "")
        try:
            from .kanban_store import KanbanStore

            store = KanbanStore(self.workspace)
            if run_id:
                store.update_run(
                    run_id,
                    metadata={
                        "last_denied_tool": name,
                        "last_denied_context": self.tool_context,
                    },
                )
            store.append_event(
                task_id,
                "tool.denied",
                actor=f"tool_router:{self.tool_context}",
                run_id=run_id,
                message=f"Tool '{name}' denied in context '{self.tool_context}'.",
                metadata={
                    "tool": name,
                    "context": self.tool_context,
                    "claim_id": claim_id,
                    "arg_keys": sorted(str(key) for key in args.keys()),
                },
            )
        except Exception as exc:
            logger.debug("runtime tool event publish failed for %s: %s", name, exc)

    def available_tools(self) -> list[str]:
        """Retorna união de tools built-in e tools registradas externamente (ToolRegistry)."""
        built_in = set(self._tools.keys())
        external: set[str] = set()
        if not self._restricted_builtin_only:
            try:
                from .tool_registry import ToolRegistry as _ToolRegistry
                external = set(_ToolRegistry.get().list_names())
            except ImportError:
                pass
        return sorted(name for name in (built_in | external) if self._is_tool_allowed_in_context(name))

    def _external_tool(self, name: str):
        if self._restricted_builtin_only:
            return None
        try:
            from .tool_registry import ToolRegistry

            return ToolRegistry.get().get_tool(name)
        except ImportError:
            return None

    def tool_info(self, name: str) -> dict:
        # Verifica registry externo primeiro
        ext_def = self._external_tool(name)
        if ext_def is not None:
            sec = self.tool_security(name)
            return {
                "name": name,
                "description": ext_def.description,
                "args": ext_def.args,
                "permission_level": sec["permission"],
                "risk_level": sec["risk"],
                "requires_approval": sec["approval"],
                "side_effects": ext_def.side_effects,
                "source": "external",
                "allowed_contexts": self._allowed_contexts_for_tool(name),
                "context_allowed": self._is_tool_allowed_in_context(name),
                "policy_source": self._tool_policy.source,
            }

        if name not in self._tools:
            raise ToolError(f"Tool desconhecida: '{name}'")
        info = self._tools[name]
        sec = self.tool_security(name)
        return {
            "name": name,
            "description": info["description"],
            "args": info["args"],
            "permission_level": sec["permission"],
            "risk_level": sec["risk"],
            "requires_approval": sec["approval"],
            "source": "builtin",
            "allowed_contexts": self._allowed_contexts_for_tool(name),
            "context_allowed": self._is_tool_allowed_in_context(name),
            "policy_source": self._tool_policy.source,
        }

    def tool_security(self, name: str) -> dict:
        """Segurança efetiva de uma tool — a mesma usada pelo dispatcher (T08).

        Extensão do ``ToolRegistry`` usa a própria declaração. Override de
        built-in nunca rebaixa: vale o maior nível de cada campo e a aprovação
        de qualquer um dos dois.
        """
        if self._restricted_builtin_only:
            return dict(_TOOL_SECURITY.get(name, _DEFAULT_SECURITY))
        return _effective_security(name)

    @property
    def policy_root(self) -> Path:
        return self._policy_root

    @property
    def event_bus(self):
        return self._event_bus

    def has_capability_tool(self, name: str) -> bool:
        """Whether an Agno capability action is registered on THIS router."""
        return name in _CAPABILITY_TOOLS and name in self._tools

    def register_capability_tool(
        self,
        name: str,
        fn,
        *,
        description: str,
        args: dict,
        operation: str,
        permission: str,
        risk: str,
        capability: str,
        action: str,
        timeout_seconds: int = 60,
        approval_summary=None,
    ) -> None:
        """Register one reviewed Agno capability action on this router only.

        Used by ``core.runtime.agno_capabilities.bridge``: the action becomes a
        regular tool of THIS instance (other routers/agents never see it), so
        context allowlist, PolicyEngine (``operation``), approvals, budget,
        timeouts and events apply unchanged. Telemetry for these tools carries
        only argument names, never values or results (plano 057, invariante 6).
        """
        if self._restricted_builtin_only:
            raise ToolError("restricted builtin mode does not accept capability tools")
        if name in self._tools and name not in _CAPABILITY_TOOLS:
            raise ToolError(f"capability tool '{name}' colide com tool existente")
        known = _CAPABILITY_TOOLS.get(name)
        meta = {"operation": operation, "capability": capability, "action": action}
        if known is not None and known != meta:
            raise ToolError(f"capability tool '{name}' já registrada com outra policy")
        _CAPABILITY_TOOLS[name] = meta
        _TOOL_SECURITY.setdefault(name, {"permission": permission, "risk": risk, "approval": False})
        if timeout_seconds > 0:
            _TOOL_TIMEOUTS.setdefault(name, int(timeout_seconds))
        self._tools[name] = {"fn": fn, "description": description, "args": dict(args)}
        if approval_summary is not None:
            # Per-instance: what the approver reads (target, effect, identity).
            self._capability_approval_summaries[name] = approval_summary

    def reset_call_count(self) -> None:
        """Reseta o contador de chamadas (use no inicio de cada sessão de agent)."""
        self._tool_call_count = 0

    def set_context(self, messages: list[dict], max_messages: int = 6) -> None:
        """G4: Store recent conversation for LLM approval context."""
        self._recent_messages = messages[-max_messages:] if len(messages) > max_messages else list(messages)

    def get_tool_schemas(self) -> list[dict]:
        """Retorna schemas de tools no formato OpenAI function calling.

        Compatível com:
        - OpenAI (GPT-4o, GPT-4-turbo)
        - Groq, Mistral, Together AI, DeepSeek (OpenAI-compat)
        - GitHub Copilot / GitHub Models

        Uso:
            schemas = router.get_tool_schemas()
            # passar em chat_with_tools(model, messages, tools=schemas)
        """
        schemas: list[dict] = []
        for name in self.available_tools():
            # O catálogo efetivo inclui extensões e seus overrides de built-ins.
            info = self.tool_info(name)
            schemas.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": info.get("description", ""),
                    "parameters": parameters_from_descriptions(info.get("args", {})),
                },
            })
        # Wave 4.5: sanitise schemas before sending to LLM (fix nullable unions,
        # unwrap single-branch combinators, etc.)
        if _SCHEMA_SANITIZER_AVAILABLE:
            schemas = _sanitize_schemas(schemas)
        return schemas

    def execute_native_call(self, tool_name: str, tool_args: dict) -> str:
        """Executa uma tool call nativa (do native function calling).

        Aceita o nome da função e os argumentos já parseados (dict).
        Encaminha para execute() com o formato JSON padrão do Tool Bridge.
        """
        action = {"action": tool_name, "args": tool_args}
        return self.execute(action)

    def _evaluate_runtime_policy(self, tool_name: str, args: dict) -> bool | None:
        from .execution_control import ExecutionControlError, checkpoint_execution, current_control
        from .provider_retry import ProviderRetryInterrupted
        checkpoint_execution()
        from .core.runtime.run_manager import RunManager, TERMINAL_RUN_STATUSES

        manager = RunManager(root=self._policy_root, event_bus=self._event_bus)
        run = manager.get_run(self._runtime_run_id) if self._runtime_run_id else None
        if run is not None:
            if run.status in TERMINAL_RUN_STATUSES:
                raise ToolError(f"run is terminal: {run.status}")
            if run.session_id != self._runtime_session_id:
                raise ToolError("runtime session does not match run")
        policy_mode = "enforce" if _POLICY_ENFORCED.get() else self._policy_mode
        wait_for_approval = self._wait_for_policy_approval or _POLICY_APPROVAL_WAIT.get() or _POLICY_ENFORCED.get()
        control = current_control()
        telegram_wait = bool(
            wait_for_approval and control is not None
            and getattr(control, "channel", None) == "telegram"
            and getattr(control, "private_chat", False) is True
        )
        operation = _policy_operation_for_tool(tool_name)
        if operation is None and not self._restricted_builtin_only:
            operation = _extension_approval_operation(tool_name)
        if operation is None:
            if self._restricted_builtin_only:
                raise ToolError("restricted builtin has no runtime policy operation")
            return
        approval_id = str(args.get("approval_id") or "")
        try:
            from .core.policy import ApprovalManager, PolicyEngine

            root = self._policy_root
            engine = PolicyEngine(workspace=self.workspace, rules_path=self._policy_rules_path,
                                  runtime_root=root)
            policy_payload = _runtime_policy_payload(self, operation, tool_name, args)
            decision = engine.evaluate(operation, policy_payload)
            if self._event_bus is not None:
                self._event_bus.publish(
                    "policy.evaluated",
                    run_id=self._runtime_run_id,
                    session_id=self._runtime_session_id,
                    tool_name=tool_name,
                    status=decision.action,
                    message=None if self._restricted_builtin_only else decision.reason,
                    data={
                        "operation": operation,
                        "risk_level": decision.risk_level,
                        "matched_rules": decision.matched_rules,
                    },
                )
            if self._restricted_builtin_only:
                if decision.action != "allow" or "approval_id" in args:
                    raise ToolError("restricted builtin requires an allow policy decision")
                return None
            approvals = ApprovalManager(root=root, event_bus=self._event_bus)
            if decision.action == "deny":
                if self._event_bus is not None:
                    self._event_bus.publish(
                        "approval.denied",
                        run_id=self._runtime_run_id,
                        session_id=self._runtime_session_id,
                        tool_name=tool_name,
                        status="denied",
                        message=decision.reason,
                        data={"operation": operation, "risk_level": decision.risk_level},
                    )
                raise ToolError(f"policy denied: {decision.reason}")
            if decision.action == "ask":
                summarize = getattr(self, "_capability_approval_summaries", {}).get(tool_name)
                if summarize is not None:
                    try:
                        decision.reason = str(summarize(args))[:300]
                    except Exception as exc:  # noqa: BLE001 - keep the policy reason
                        logger.debug("capability approval summary failed: %s", type(exc).__name__)
            needs_command_approval = False
            if (tool_name == "run_command" and self._shell_runner is not None
                    and (wait_for_approval or policy_mode == "enforce")):
                from .shell_runner import BlockedCommandError, validate_command_syntax

                command = args.get("command", "")
                command_args = validate_command_syntax(command)
                self._shell_runner._check_denylist(command)
                try:
                    self._shell_runner._check_allowlist(command_args, allow_prompt=False)
                except BlockedCommandError:
                    needs_command_approval = True
                    decision.action = "ask"
                    decision.reason = (
                        f"Comando '{self._shell_runner._base_command(command_args)}' "
                        "fora da allowlist; requer aprovação humana."
                    )
            authorization = dict(
                operation=operation, tool_name=tool_name, payload=args,
                run_id=self._runtime_run_id, session_id=self._runtime_session_id,
            )
            if approval_id:
                if approvals.authorize(approval_id, **authorization, resume_run=True):
                    return True
                raise ToolError("approval does not authorize this call or was already consumed")
            if decision.action == "ask":
                # Match the CLI's explicit permanent command authorization.
                # Only the stock shell rule is covered; custom policy still asks.
                if operation == "shell.execute" and tool_name == "run_command" and set(decision.matched_rules) == {"shell.execute.ask"}:
                    from .shell_runner import ShellRunner, load_learned_commands, validate_command_syntax

                    base = ShellRunner._base_command(validate_command_syntax(str(args.get("command", ""))))
                    if base in load_learned_commands():
                        return
                if approvals.authorize(None, **authorization):
                    return True
                if _use_approved_call(operation, tool_name, args):
                    if self._event_bus is not None:
                        self._event_bus.publish(
                            "approval.accepted", run_id=self._runtime_run_id, session_id=self._runtime_session_id,
                            tool_name=tool_name, status="card", message=f"aprovado no card: {decision.reason}",
                            data={"operation": operation, "risk_level": decision.risk_level})
                    return True
                # Modo audit: registra a trilha e deixa passar (operador presente;
                # sem fluxo de aprovar-e-retomar no chat, bloquear todo shell
                # quebraria o uso normal). deny já foi tratado acima e bloqueia.
                # Escrita externa (ALWAYS_ASK_OPERATIONS) nunca é auto-aprovada.
                from .core.policy.engine import ALWAYS_ASK_OPERATIONS

                if (policy_mode == "audit" and not needs_command_approval
                        and operation not in ALWAYS_ASK_OPERATIONS):
                    if self._event_bus is not None:
                        self._event_bus.publish(
                            "approval.accepted",
                            run_id=self._runtime_run_id,
                            session_id=self._runtime_session_id,
                            tool_name=tool_name,
                            status="auto",
                            message=f"auto-approved (audit mode): {decision.reason}",
                            data={"operation": operation, "risk_level": decision.risk_level},
                        )
                    return
                # O run precisa entrar em espera ANTES de a aprovação ficar
                # visível. Caso contrário, um clique rápido pode resolver o
                # record enquanto o run ainda está "running" e o Kernel rejeita
                # a transição running → queued.
                before_publish = None
                approval_ttl = None
                if telegram_wait:
                    approval_ttl = 600.0

                    def _register_waiter(pending_record):
                        registered = control.begin_approval_wait(
                            pending_record.id, pending_record.payload_digest or "",
                            pending_record.expires_at,
                        )
                        if not registered:
                            raise ToolError("Telegram approval waiter could not be registered")

                    before_publish = _register_waiter
                record = approvals.request(
                    operation=operation,
                    tool_name=tool_name,
                    reason=decision.reason,
                    risk_level=decision.risk_level,
                    payload=args,
                    run_id=self._runtime_run_id,
                    session_id=self._runtime_session_id,
                    suspend_run=run is not None or bool(wait_for_approval),
                    expires_in_seconds=approval_ttl,
                    before_publish=before_publish,
                )
                if wait_for_approval and self._runtime_run_id:
                    if telegram_wait:
                        if not record.expires_at:
                            raise ToolError("Telegram approval is missing its persisted deadline")
                        expires_at = datetime.fromisoformat(record.expires_at)
                        wait_seconds = max(0.0, (expires_at - datetime.now(expires_at.tzinfo)).total_seconds())
                    else:
                        wait_seconds = max(
                            1.0,
                            _APPROVAL_WAIT_S.get() or float(os.environ.get("BAUER_APPROVAL_WAIT_SECONDS", "3600")),
                        )
                    deadline = time.monotonic() + wait_seconds
                    try:
                        while time.monotonic() < deadline:
                            checkpoint_execution()
                            run = manager.get_run(self._runtime_run_id)
                            if run is None or run.status in TERMINAL_RUN_STATUSES:
                                if not telegram_wait and run is not None:
                                    from .agno_runtime import Governance

                                    try:
                                        Governance(
                                            runs=manager, bus=self._event_bus,
                                            approvals=approvals,
                                        ).expire_approval(record.id)
                                    except ValueError as exc:
                                        logger.debug("Could not expire stopped approval (%s)", type(exc).__name__)
                                raise ToolError(
                                    f"approval stopped: run is {run.status if run else 'missing'}"
                                )
                            current = approvals.get(record.id)
                            if current is None:
                                raise ToolError("approval request disappeared")
                            if current.status == "approved":
                                latest_decision = PolicyEngine(
                                    workspace=self.workspace, rules_path=self._policy_rules_path,
                                    runtime_root=root,
                                ).evaluate(operation, args)
                                if latest_decision.action == "deny":
                                    raise ToolError(f"policy denied: {latest_decision.reason}")
                                if approvals.authorize(record.id, **authorization, resume_run=True):
                                    checkpoint_execution()
                                    return True
                                if current.consumed_at:
                                    raise ToolError("approval was already consumed")
                            if current.status in {"denied", "expired", "cancelled"}:
                                raise ToolError(f"approval {current.status}")
                            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
                        if telegram_wait:
                            approvals.resolve_for_run(record.id, "expired", run_status=None)
                            raise ToolError(f"approval timed out after {wait_seconds:g}s")
                        from .agno_runtime import Governance

                        kernel = Governance(runs=manager, bus=self._event_bus, approvals=approvals)
                        try:
                            kernel.expire_approval(record.id)
                        except ValueError:
                            kernel._fecha(
                                self._runtime_run_id, "failed", None, "approval timed out before execution")
                        raise ToolError(
                            f"approval timed out: approval_id={record.id} "
                            f"wait_seconds={wait_seconds:g}"
                        )
                    finally:
                        if telegram_wait:
                            try:
                                pending = approvals.get(record.id)
                                if pending is not None and pending.status == "pending":
                                    approvals.resolve_for_run(record.id, "expired", run_status=None)
                            except (KeyError, ValueError) as exc:
                                logger.debug("Could not expire abandoned approval (%s)", type(exc).__name__)
                            control.end_approval_wait(record.id)
                raise ToolError(
                    f"waiting_approval: approval_id={record.id} operation={operation} "
                    f"risk={decision.risk_level} reason={decision.reason}"
                )
        except ToolError:
            raise
        except (ProviderRetryInterrupted, ExecutionControlError):
            raise
        except Exception as exc:
            raise ToolError(f"policy evaluation failed: {exc}") from exc

    def execute(self, action_json: str | dict) -> str:
        """Parseia, valida e executa uma tool action.

        Aceita:
          - string JSON pura
          - string com bloco markdown ```json ... ```
          - dict já parsado

        Retorna resultado como string. Levanta ToolError ou SandboxError em falha.
        """
        from .execution_control import ExecutionControlError, checkpoint_execution, current_control
        from .provider_retry import ProviderRetryInterrupted
        checkpoint_execution()
        action = self._parse(action_json)

        name = action.get("action", "")
        if not name:
            raise ToolError(
                "Campo 'action' ausente no JSON.\n"
                "Exemplo: {\"action\": \"list_dir\", \"args\": {\"path\": \".\"}}"
            )

        # Resolve função — registry externo tem prioridade sobre built-ins
        _ext_def = self._external_tool(name)
        _ext_fn = _ext_def.fn if _ext_def is not None else None

        if _ext_fn is None and name not in self._tools:
            available = ", ".join(self.available_tools())
            raise ToolError(
                f"Tool desconhecida: '{name}'.\n"
                f"Disponiveis: {available}"
            )

        args = action.get("args", {})
        if not isinstance(args, dict):
            raise ToolError("Campo 'args' deve ser um objeto JSON.")

        if not self._is_tool_allowed_in_context(name):
            self._record_tool_denied(name, args)
            raise ToolError(
                f"tool denied: '{name}' nao permitido no contexto '{self.tool_context}'."
            )

        # HARDLINE is unconditional. Evaluate it before runtime policy can
        # persist an approval request, otherwise a dangerous command could
        # briefly appear as approvable in another surface.
        if _APPROVAL_AVAILABLE and name in {"run_command", "execute_code", "process"}:
            is_process_start = name != "process" or str(args.get("action", "")).strip().lower() == "start"
            _hardline_command = str(args.get("command", args.get("code", "")) or "")
            if is_process_start and _hardline_command.strip():
                _hardline = _detect_hardline_command(_hardline_command)
                if _hardline is not None:
                    raise ToolError(
                        f"[BLOCKED] HARDLINE: {_hardline.description}"
                    )
                if name == "process" and self._shell_runner is not None:
                    try:
                        self._shell_runner._check_denylist(_hardline_command)
                    except Exception as exc:
                        raise ToolError(f"[BLOCKED] denylist: {exc}") from exc
                if name == "execute_code":
                    from .tools.execution import code_denylist_reason

                    denial = code_denylist_reason(_hardline_command)
                    if denial is not None:
                        raise ToolError(f"[BLOCKED] execute_code denylist bloqueado: {denial}")

        approved_call = False
        # Channel-native governed workers can enable policy for just their
        # current execution via ContextVar. Do not mutate this shared router:
        # other concurrent channels and direct CLI callers keep their own
        # configured policy behavior.
        if self._restricted_builtin_only or self._policy_enabled or _POLICY_APPROVAL_WAIT.get() or _POLICY_ENFORCED.get():
            approved_call = self._evaluate_runtime_policy(name, args) is True
        checkpoint_execution()
        approved_shell_tool = name == "run_command" or (
            name == "process" and str(args.get("action", "")).strip().lower() == "start"
        )
        approved_command = args.get("command") if approved_call and approved_shell_tool else None

        # LIMITS-001: enforça max_tool_calls por sessão (chamada interna
        # governada já foi contada pela tool externa que a originou).
        if not _INNER_GOVERNED_CALL.get():
            self._tool_call_count += 1
        if self._max_tool_calls is not None and self._tool_call_count > self._max_tool_calls:
            raise ToolError(
                f"Limite de {self._max_tool_calls} chamadas de tool por sessão atingido. "
                "Use reset_call_count() para iniciar nova sessão ou aumente max_tool_calls."
            )

        # Wave 4.5: command guards — HARDLINE always blocked; DANGEROUS denied
        # when no interactive approver is available (non-interactive mode).
        # `process` incluso: start executa comando arbitrário (Popen) e passava
        # por fora de TODOS os guards do run_command.
        if _APPROVAL_AVAILABLE and name in {"run_command", "execute_code", "process"}:
            _cmd = str(args.get("command", args.get("code", "")) or "")
            if _cmd.strip():  # process list/poll/log/kill não têm comando
                _guard_dec = _check_command_guards(
                    _cmd, approval_callback=self._approval_callback, yolo=False
                )
                if _guard_dec.action == "denied":
                    raise ToolError(
                        f"[BLOCKED] {_guard_dec.scope.upper()}: {_guard_dec.reason}"
                    )

        # SAFETY-002 / T06: dry_run simula TODA chamada com efeito, decidida por
        # tool e por ação em tool_effects (default seguro p/ extensões), antes
        # do handler e antes de qualquer gate que dependa de "não dry_run".
        if self._dry_run and _call_has_side_effects(
            name, args, external=_ext_def,
            capability_permission=(
                _TOOL_SECURITY.get(name, {}).get("permission") if name in _CAPABILITY_TOOLS else None
            ),
        ):
            sec = self.tool_security(name)
            return str(DryRunResult(
                tool=name,
                summary=(
                    f"[{sec.get('permission','?')} / risco:{sec.get('risk','?')}] "
                    f"Teria executado com args: {json.dumps(args, ensure_ascii=False)[:200]}"
                ),
            ))

        # App Factory: gate de Spec-Driven Development + containment.
        #  - Containment: se há projeto ativo (app_factory_init com path), toda
        #    escrita deve ficar DENTRO da pasta da ideia — nada solto na raiz nem
        #    em pastas irmãs. Bloqueia com orientação de onde escrever.
        #  - Gate: em projetos governados, bloqueia CÓDIGO antes dos 7 docs de
        #    planejamento. Docs/, README e .env.example permanecem liberados.
        # Sem projeto ativo e sem governança, é no-op.
        _AF_GUARDED = {
            "write_file": "path", "append_file": "path", "patch": "path",
            "create_dir": "path", "move_file": "dst",
        }
        if name in _AF_GUARDED and not self._dry_run:
            _target = str(args.get(_AF_GUARDED[name], "") or "")
            if _target:
                try:
                    from pathlib import Path as _P
                    from . import app_factory as _af
                    # 1. Containment no projeto ativo (1 ideia = 1 pasta) —
                    #    usa o target cru (relativo ao workspace) p/ mensagem clara.
                    _ok, _why = _af.check_containment(self.workspace, _target)
                    # 2. Gate de planejamento, no projeto correto (ativo se houver,
                    #    senão a raiz). can_write_code resolve o target relativo ao
                    #    project_dir → passamos ABSOLUTO p/ evitar prefixo duplicado
                    #    quando o projeto é uma subpasta.
                    if _ok:
                        _active = _af.get_active_project(self.workspace)
                        _proj = _active if _active is not None else self.workspace
                        _tp = _P(_target)
                        _abs_target = _tp if _tp.is_absolute() else (_P(self.workspace) / _tp)
                        _ok, _why = _af.can_write_code(_proj, str(_abs_target))
                except Exception:  # noqa: BLE001 — nunca quebrar o fluxo por causa do gate
                    _ok, _why = True, ""
                if not _ok:
                    return f"[App Factory] {_why}"

        # G4: LLM approval for high-risk tools (fail-open if aux unavailable)
        #
        # Só roda quando o router tem um llm_client (um "cérebro"). Um router
        # montado só para executar tools, sem LLM (fixtures de teste de fs/shell,
        # utilitários da CLI), não deve disparar uma chamada de aprovação — o
        # llm_evaluate_tool resolveria o approval_model do config.yaml do CWD e
        # faria uma chamada de rede não-determinística que pode NEGAR a tool
        # (retornando string em vez de levantar ToolError). Era a raiz de um
        # flake de CI onde delete_file/run_command "DID NOT RAISE ToolError"
        # dependendo do config.yaml ambiente e da resposta do modelo.
        _sec = self.tool_security(name)
        if _sec.get("approval") and not self._dry_run and self._llm_client is not None:
            try:
                checkpoint_execution()
                from .llm_approval import llm_evaluate_tool
                _approval = llm_evaluate_tool(name, args, self._recent_messages)
                if not _approval.approved:
                    return (
                        f"[LLM Approval Negado] A tool '{name}' foi rejeitada. "
                        f"Motivo: {_approval.reason}. "
                        + (f"Sugestão: {_approval.suggestion}" if _approval.suggestion else "")
                    )
            except (ProviderRetryInterrupted, ExecutionControlError):
                raise
            except Exception:
                pass  # approval nunca bloqueia por erro técnico

        self._emit_tool_hook("pre_tool_call", action=name, args=args)

        # SEG-3: audit com medição de tempo
        import time as _time
        _t0 = _time.monotonic()
        _audit_error: Exception | None = None
        self._publish_tool_event(
            "tool.call.requested",
            name,
            args,
            status="requested",
        )

        try:
            # Per-tool timeout enforcement (Wave E)
            _timeout_sec = _TOOL_TIMEOUTS.get(name, 0)
            _fn = (_ext_fn if _ext_fn is not None else self._tools[name]["fn"])
            if approved_command is not None and self._shell_runner is not None and _ext_fn is None:
                # Install the grant inside the worker, including timed tools.
                # No shared allowlist mutation or model-provided bypass flag.
                _command_fn = _fn

                def _fn(call_args):
                    with self._shell_runner.approved_call(approved_command):
                        return _command_fn(call_args)
            if current_control() is not None:
                _controlled_tool_fn = _fn

                def _fn(call_args):
                    control = current_control()
                    if control is not None:
                        control.before_tool()
                    return _controlled_tool_fn(call_args)
            if name.startswith("browser_"):
                # G18: TODA browser tool roda na MESMA thread dedicada e persistente.
                # Playwright sync e thread-affine (greenlet): a pagina criada num
                # browser_navigate so pode ser dirigida pela thread que a criou.
                # Tools sem timeout configurado (browser_scroll/back/console/...)
                # NAO podem rodar inline na thread chamadora — senao da
                # "greenlet.error: Cannot switch to a different thread".
                import concurrent.futures as _cf
                from contextvars import copy_context
                _pool = self._get_browser_executor()
                _future = _pool.submit(copy_context().run, _fn, args)
                _eff_timeout = _timeout_sec if _timeout_sec > 0 else 60
                try:
                    result = _future.result(timeout=_eff_timeout)
                except _cf.TimeoutError as _te:
                    control = current_control()
                    if control is not None and control.tool_timeout_cancels:
                        control.request_cancel()
                        result = _future.result()
                    else:
                        raise ToolError(
                            f"Tool '{name}' excedeu o timeout de {_eff_timeout}s. "
                            "Tente novamente com uma operação mais simples ou aumente timeout_seconds em tools.yaml."
                        ) from _te
            elif _timeout_sec > 0:
                import concurrent.futures as _cf
                from contextvars import copy_context
                if not _TIMED_TOOL_SLOTS.acquire(blocking=False):
                    raise ToolError(
                        f"Tool '{name}' não pôde iniciar: limite de workers com timeout atingido. "
                        "Aguarde uma operação em andamento terminar."
                    )
                try:
                    _future = _TIMED_TOOL_EXECUTOR.submit(copy_context().run, _fn, args)
                except Exception:
                    _TIMED_TOOL_SLOTS.release()
                    raise
                _future.add_done_callback(lambda _done: _TIMED_TOOL_SLOTS.release())
                try:
                    result = _future.result(timeout=_timeout_sec)
                except _cf.TimeoutError as _te:
                    control = current_control()
                    if control is not None and control.tool_timeout_cancels:
                        control.request_cancel()
                        result = _future.result()
                    else:
                        raise ToolError(
                            f"Tool '{name}' excedeu o timeout de {_timeout_sec}s. "
                            "Tente novamente com uma operação mais simples ou aumente timeout_seconds em tools.yaml."
                        ) from _te
            else:
                # Tool externa (ToolRegistry) tem prioridade sobre built-in
                result = _fn(args)
        except Exception as _exc:
            _audit_error = _exc
            _duration_ms = (_time.monotonic() - _t0) * 1000
            error_message = type(_exc).__name__ if self._restricted_builtin_only else str(_exc)[:300]
            if not self._restricted_builtin_only and name in _CAPABILITY_TOOLS:
                audit_error_message = type_only_error(str(_exc))
            else:
                audit_error_message = error_message
            if self._audit is not None:
                self._audit.log_tool_call(
                    name, {} if self._restricted_builtin_only else _telemetry_args(name, args),
                    status="error",
                    duration_ms=_duration_ms,
                    error_msg=audit_error_message,
                )
            # Plugin hooks — post_tool_call (erro)
            self._publish_tool_event(
                "tool.call.failed",
                name,
                args,
                status="failed",
                duration_ms=_duration_ms,
                error=error_message,
            )
            self._emit_tool_hook("post_tool_call", action=name, args=args, result=None, error=_exc)
            raise

        _duration_ms = (_time.monotonic() - _t0) * 1000

        # Sanitiza surrogates antes de qualquer outra operação no resultado
        # (nomes de arquivo no Windows podem conter U+D800–U+DFFF via os.fsdecode)
        result = _sanitize_surrogates(result)

        # Escanear output de tools por segredos antes de retornar
        try:
            from .secrets_scanner import scan as _scan_secrets
            scan_result = _scan_secrets(result, redact=True)
            if scan_result.found:
                secrets_found = [m["name"] for m in scan_result.matches]
                logger.info(
                    "[secrets_scanner] Segredos detectados no output de '%s': %s. "
                    "Redagidos automaticamente.",
                    name, ", ".join(sorted(set(secrets_found))),
                )
                result = scan_result.redacted_text
        except Exception:
            pass  # scanner nunca bloqueia execução

        # Escanear output de tools por binários/shellcode suspeitos
        try:
            from .binary_scanner import scan as _scan_binary
            _bin_result = _scan_binary(result)
            if _bin_result.is_suspicious:
                logger.warning(
                    "[binary_scanner] Conteúdo suspeito no output de '%s': %s",
                    name, _bin_result.summary(),
                )
                if _bin_result.is_binary:
                    result = (
                        f"[binary_scanner] AVISO: output de '{name}' parece ser um executável binário "
                        f"({_bin_result.summary()}). Conteúdo suprimido por segurança."
                    )
        except Exception:
            pass  # scanner nunca bloqueia execução

        # SEG-3: audit de sucesso
        preview = result[:200] if isinstance(result, str) and not self._restricted_builtin_only else None
        if self._audit is not None:
            self._audit.log_tool_call(
                name, {} if self._restricted_builtin_only else _telemetry_args(name, args),
                status="ok",
                duration_ms=_duration_ms,
                result_preview=preview if name not in _CAPABILITY_TOOLS else None,
            )

        # Plugin hooks — post_tool_call (sucesso)
        self._publish_tool_event(
            "tool.call.completed",
            name,
            args,
            status="completed",
            duration_ms=_duration_ms,
            result_preview=preview,
        )
        self._emit_tool_hook("post_tool_call", action=name, args=args, result=result, error=None)

        return result

    def _emit_tool_hook(self, event: str, **kwargs) -> None:
        if self._restricted_builtin_only:
            return
        try:
            from .plugin_hooks import hooks as _hooks

            if event == "pre_tool_call":
                _hooks.ensure_plugins_loaded()
            _hooks.emit(event, **kwargs)
        except Exception:
            pass  # hooks nunca bloqueiam execução

    def _publish_tool_event(
        self,
        event_type: str,
        tool_name: str,
        args: dict,
        *,
        status: str,
        duration_ms: float | None = None,
        error: str | None = None,
        result_preview: str | None = None,
    ) -> None:
        if self._event_bus is None:
            return
        _security = self.tool_security(tool_name)
        data = {
            "permission": _security.get("permission"),
            "risk": _security.get("risk"),
        }
        if not self._restricted_builtin_only:
            data["args"] = _telemetry_args(tool_name, args)
        capability_meta = _CAPABILITY_TOOLS.get(tool_name)
        if capability_meta is not None:
            data["capability"] = capability_meta["capability"]
            data["action"] = capability_meta["action"]
            data["operation"] = capability_meta["operation"]
            result_preview = None
            error = type_only_error(error)
        if duration_ms is not None:
            data["duration_ms"] = duration_ms
        if result_preview is not None:
            data["result_preview"] = result_preview
        try:
            self._event_bus.publish(
                event_type,  # type: ignore[arg-type]
                run_id=self._runtime_run_id,
                session_id=self._runtime_session_id,
                tool_name=tool_name,
                status=status,
                message=error,
                data=data,
            )
        except Exception as exc:
            if self._restricted_builtin_only:
                raise ToolError("restricted builtin audit unavailable") from exc

    # --- sandbox ---------------------------------------------------------------

    @staticmethod
    def _check_within_workspace(resolved: Path, workspace_resolved: Path) -> None:
        """Verifica se resolved está dentro de workspace_resolved.
        Usa relative_to() (mais robusto que startswith em strings).
        """
        try:
            resolved.relative_to(workspace_resolved)
        except ValueError:
            raise SandboxError(
                f"Acesso negado: path resolve para fora do workspace.\n"
                f"  Workspace (raiz permitida): {workspace_resolved}\n"
                f"  Tentativa (fora do sandbox): {resolved}\n"
                f"Use apenas paths relativos DENTRO do workspace.\n"
                f"  Para listar o conteudo: list_dir com path='.'\n"
                f"  Para subdir: 'subdir' ou 'subdir/arquivo.py'\n"
                f"  '..' funciona se nao sair do workspace (ex: 'a/../b' → 'b')."
            )

    def _sandbox(self, path: str) -> Path:
        """Resolve path dentro do workspace. Bloqueia qualquer saída do sandbox.

        Proteção em duas camadas (inspirado em Hermes path_security.py):
          1. Normalização de paths absolutos gerados por modelos
          2. Verificação pós-resolve via relative_to() — bloqueio definitivo
             (cobre '..', symlinks, paths absolutos, e qualquer tentativa de fuga)

        Também normaliza paths absolutos que modelos frequentemente geram:
          /workspace/foo.txt  → foo.txt   (strip do prefixo workspace)
          /foo.txt            → foo.txt   (strip de / inicial — atalho de 1 componente)

        Note: `..` é PERMITIDO desde que o path resolvido fique dentro do workspace.
        Ex: 'subdir/../outro' → 'outro' (válido).
        Ex: '../fora_do_workspace' → BLOQUEADO pela Camada 2.
        """

        # --- Camada 2: normalização de paths absolutos --------------------------
        ws_name = self.workspace.name
        p_raw = Path(path)
        ws_resolved = self.workspace.resolve()

        if p_raw.is_absolute():
            non_root_parts = p_raw.parts[1:]  # remove '/' ou 'C:\' inicial

            if non_root_parts and non_root_parts[0] == ws_name:
                # Caso: /workspace_name/rest → tratar como caminho relativo 'rest'
                path = "/".join(non_root_parts[1:]) if len(non_root_parts) > 1 else "."
            elif len(non_root_parts) <= 1:
                # Caso: /filename.txt → strip '/' e tratar como relativo
                path = non_root_parts[0] if non_root_parts else "."
            else:
                # Caminho absoluto com múltiplos componentes fora do workspace
                try:
                    resolved = p_raw.resolve()
                except Exception as exc:
                    raise SandboxError(f"Path invalido: '{path}': {exc}") from exc
                self._check_within_workspace(resolved, ws_resolved)
                return resolved
        else:
            # Caminho relativo: normaliza /workspace/ ou \workspace\ que o modelo adiciona
            normalized = path.lstrip("/\\")
            if normalized == ws_name or normalized.startswith(ws_name + "/") or normalized.startswith(ws_name + "\\"):
                normalized = normalized[len(ws_name):].lstrip("/\\")
            path = normalized or "."

        # --- Camada 3: resolve + relative_to() ----------------------------------
        try:
            resolved = (self.workspace / path).resolve()
        except Exception as exc:
            raise SandboxError(f"Path invalido: '{path}': {exc}") from exc

        self._check_within_workspace(resolved, ws_resolved)
        return resolved

    # --- parser ----------------------------------------------------------------

    def _parse(self, action_json: str | dict) -> dict:
        if isinstance(action_json, dict):
            return action_json

        text = action_json.strip()

        # Extrai JSON de bloco markdown ```json ... ``` ou ``` ... ```
        m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
        if m:
            text = m.group(1).strip()

        try:
            result = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ToolError(
                f"JSON invalido: {exc}\n"
                f"Entrada (primeiros 200 chars): {action_json[:200]}"
            ) from exc

        if not isinstance(result, dict):
            raise ToolError("A action JSON deve ser um objeto ({{...}}), nao lista ou valor simples.")

        return result


_DEFAULT_SECURITY = {"permission": "read", "risk": "low", "approval": False}


def _level(order: tuple[str, ...], value: str) -> int:
    # Nível desconhecido conta como o mais alto (nunca rebaixa por typo).
    return order.index(value) if value in order else len(order)


def _effective_security(name: str) -> dict:
    """Segurança efetiva (built-in, extensão ou override) — sprint 61, T08."""
    builtin = _TOOL_SECURITY.get(name)
    try:
        from .tool_registry import ToolRegistry as _ToolRegistry
        ext = _ToolRegistry.get().get_tool(name)
    except ImportError:
        ext = None
    if ext is None:
        return dict(builtin or _DEFAULT_SECURITY)
    declared = {"permission": str(ext.permission), "risk": str(ext.risk),
                "approval": bool(ext.requires_approval)}
    if builtin is None:
        return declared
    return {
        "permission": max(builtin["permission"], declared["permission"],
                          key=lambda v: _level(_PERMISSION_LEVELS, v)),
        "risk": max(builtin["risk"], declared["risk"], key=lambda v: _level(_RISK_LEVELS, v)),
        "approval": bool(builtin["approval"]) or declared["approval"],
    }


def _extension_approval_operation(tool_name: str) -> str | None:
    """T08: extensão do ToolRegistry com ``requires_approval=True`` (ou override
    que herda aprovação) passa pela policy ``tool.approval`` (default ``ask``)."""
    try:
        from .tool_registry import ToolRegistry as _ToolRegistry
        if _ToolRegistry.get().get_tool(tool_name) is None:
            return None
    except ImportError:
        return None
    return "tool.approval" if _effective_security(tool_name).get("approval") else None


def _runtime_policy_payload(router: "ToolRouter", operation: str, tool_name: str, args: dict) -> dict:
    """Payload que a regra avalia. Só a avaliação o usa: a autorização e o
    digest da aprovação continuam presos aos `args` originais da chamada."""
    if operation == "network.http":
        # Sprint 62 (T02): URL/método/host normalizados e detecção de segredo
        # feita pelo runtime, não só pela flag do modelo.
        from .tools.web import network_policy_payload

        return network_policy_payload(args)
    if operation == "network.search" and tool_name == "web_search":
        from .tools.web import search_policy_payload

        return search_policy_payload(router, args)
    if operation == "mcp.call" and tool_name in {"mcp_call", "mcp_list_tools"}:
        from .tools.mcp import mcp_policy_payload

        return mcp_policy_payload(router, tool_name, args)
    if operation == "agent.delegate" and tool_name == "delegate_task":
        return router._delegate_policy_payload(args)
    if operation == "tool.approval":
        # O nome vem do runtime (depois dos args) para o modelo não forjá-lo.
        return {**args, "tool_name": tool_name}
    return args


def _policy_operation_for_tool(tool_name: str) -> str | None:
    mapping = {
        "run_command": "shell.execute",
        "execute_code": "shell.execute",
        "process": "shell.execute",
        "delete_file": "filesystem.delete",
        "write_file": "filesystem.write",
        "append_file": "filesystem.write",
        "patch": "filesystem.write",
        "move_file": "filesystem.write",
        "create_dir": "filesystem.write",
        "read_file": "filesystem.read",
        "list_dir": "filesystem.read",
        "glob_files": "filesystem.read",
        "regex_search": "filesystem.read",
        "search_text": "filesystem.read",
        # Sprint 62 (T02): tools que fazem request para URL escolhida pelo
        # modelo.
        "http_request": "network.http",
        "web_fetch": "network.http",
        # Sprint 69: destino vem do config (backend de busca, servidor MCP,
        # registry de agentes); o modelo escolhe só o conteúdo. Contrato
        # próprio por operação — ver _runtime_policy_payload.
        "web_search": "network.search",
        "mcp_call": "mcp.call",
        "mcp_list_tools": "mcp.call",
        "delegate_task": "agent.delegate",
        # Sprint 69: built-in com approval=True sem operação própria passa
        # pela mesma aprovação humana das extensões (default ask).
        "lsp_rename": "tool.approval",
        "social_post": "social.publish",
        "channel_send": "social.publish",
        "send_message": "social.publish",
        "browser_click": "os.ui_control",
        "browser_type": "os.ui_control",
        "browser_press": "os.ui_control",
        "browser_cdp": "os.ui_control",
    }
    operation = mapping.get(tool_name)
    if operation is None and tool_name in _CAPABILITY_TOOLS:
        operation = _CAPABILITY_TOOLS[tool_name]["operation"]
    return operation


#: Agno capability actions registered through ``register_capability_tool``.
#: Name → {operation, capability, action}. Static manifest metadata, not a
#: grant: a router only executes the names registered on its own instance.
_CAPABILITY_TOOLS: dict[str, dict[str, str]] = {}


def type_only_error(error: "str | None") -> "str | None":
    """Keep only the exception-ish prefix of a capability error message."""
    if not error:
        return error
    head = str(error).split(":", 1)[0].strip()
    return head[:80] or "error"


def _telemetry_args(tool_name: str, args: dict) -> dict:
    """Capability tools publish argument names only (values may be private)."""
    if tool_name in _CAPABILITY_TOOLS:
        return {"arg_keys": sorted(str(key) for key in args)}
    return args

    # P4: todas as tools por categoria foram extraídas para bauer/tools/*.py
    # (mixins herdados na declaração da classe). Esta classe contém agora só o
    # núcleo: __init__, dispatch (execute/_parse/execute_native_call), sandbox,
    # segurança/contexto e os schemas registrados em self._tools.
