"""Bauer Agent — modo servidor HTTP (Fases A2/A3/A4/A5).

Endpoints:
  GET  /health                 — liveness check
  GET  /status                 — modelo, contexto, tools
  GET  /tools                  — lista tools disponíveis
  GET  /metrics                — métricas Prometheus (text/plain)
  GET  /sessions               — lista sessões ativas  [auth]
  DELETE /sessions/{id}        — remove sessão         [auth]
  POST /chat                   — envia mensagem, recebe resposta completa [auth]
  POST /transcribe             — transcreve áudio (multipart) em texto [auth]
  POST /speak                  — sintetiza uma resposta em WAV [auth]
  GET  /stream?message=&session_id=  — resposta em tempo real via SSE [auth]

  # OpenAI-compatible (Claw3D / virtual office integration)
  POST /v1/chat/completions    — OpenAI-compat, stream ou batch [auth]
  GET  /v1/models              — lista modelos disponíveis

Auth: header X-API-Key ou Authorization: Bearer <key>
      Ignorado se serve.api_key estiver vazio no config.yaml.

Rate Limiting: configurável via config.yaml → serve.rate_limit
  requests: 60     # máximo de requisições por janela
  window_s: 60     # janela de tempo em segundos
  Retorna 429 Too Many Requests quando excedido.
  Desativado se requests <= 0.

Claw3D / Virtual Office:
  Configure o floor "local-runtime" no Claw3D com:
    url:         http://localhost:7770   (porta padrão do bauer serve)
    adapterType: custom
  O endpoint /v1/chat/completions segue o protocolo OpenAI SSE, compatível com
  hermes-gateway-adapter.js e qualquer cliente OpenAI-compatible.
  Header X-Hermes-Session-Id é honrado para retomada de sessão.
"""

import contextlib
import hmac
import os
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Optional

from .server_streaming import StreamGate as _StreamGate
from .server_streaming import sse_frame as _sse
from .server_streaming import strip_action_blocks as _strip_action_block
from .server_bootstrap import (
    effective_workspace as _effective_ws,
    require_fastapi as _require_fastapi,
    warmup_ollama_model as _warmup_ollama_model,
)
from .server_observability import (
    Metrics as _Metrics,
    ObservabilityDeps as _ObservabilityDeps,
    RateLimiter as _RateLimiter,
    client_ip_from as _client_ip_from,
    parse_trusted_proxies as _parse_trusted_proxies,
    register_observability_routes as _register_observability_routes,
)

# Timeout de turno (wall-clock) do loop de tool-calling em /stream — sem isso,
# uma sessao que entra num loop de tool calls (ou uma chamada de LLM/tool
# travada) fica pendurada pra sempre: a SSE nunca fecha, a UI mostra
# "gerando..." indefinidamente e nao ha nenhum sinal de erro. Mesma logica do
# BAUER_GATEWAY_TURN_TIMEOUT do gateway (channel_base.py), aplicada aqui pro
# /stream do bauer serve.
#
# 3600s (60min): tarefas longas de desenvolvimento podem exigir muitas
# rodadas de tool call. O prazo continua configurável por ambiente para
# instalações que precisem de um limite menor ou maior.
_STREAM_TURN_TIMEOUT_SECONDS = int(os.environ.get("BAUER_SERVE_TURN_TIMEOUT", "3600"))


def _is_text_approval_confirmation(message: str) -> bool:
    """Recognize only an unambiguous human confirmation token.

    This is deliberately narrower than normal conversational intent. It is
    used only when the same session has exactly one pending approval, so a
    sentence such as "sim, faça isso" cannot accidentally authorize a tool.
    """
    normalized = unicodedata.normalize("NFKD", str(message or ""))
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    normalized = " ".join(normalized.casefold().strip().split())
    return normalized in {
        "confirmo", "confirmar", "aprovo", "aprovado", "pode executar",
        "sim, aprovo", "sim aprovo", "sim, pode executar", "sim pode executar",
    }

# Teto de chars do PROJECT.md auto-injetado por turno (B da "memória por
# projeto"). Cabeçalho, não o arquivo inteiro: é pago a cada turno e prompt
# longo degrada modelos fracos (mesma razão do cap de skill em skill_match).
# O resto fica sob demanda via read_file. Ajustável por env.
_PROJECT_BRIEF_CAP = int(os.environ.get("BAUER_SERVE_PROJECT_BRIEF_CHARS", "1500"))

# Prefetch de memória (decisões + sessões) por turno. Roda SÍNCRONO no handler
# do request, antes do primeiro byte — com busca semântica que pode custar até
# ~2s no pior caso (projeto com decisions.db grande). Ligado por padrão; quem
# priorizar time-to-first-token pode desligar via env.
_MEMORY_PREFETCH_ENABLED = os.environ.get(
    "BAUER_SERVE_MEMORY_PREFETCH", "1"
).strip().lower() not in ("0", "false", "no", "")

# Modo da Policy Engine no serve (B0 — governança). Regras default classificam
# shell.execute/filesystem.delete como "ask"; num serve local de um operador só,
# bloquear todo shell quebraria o uso normal — daí o default "audit":
#   off     — não avalia policy (comportamento pré-B0).
#   audit   — avalia e emite policy.evaluated (popula o audit report); "deny"
#             BLOQUEIA (segurança real, ex.: exfiltração de segredo); "ask" PASSA
#             com registro approval.accepted (auto — operador presente).
#   enforce — "ask" BLOQUEIA e cria approval pendente (para uso desatendido ou
#             quando existir fluxo de aprovar-e-retomar no chat).
_SERVE_POLICY_MODE = os.environ.get("BAUER_SERVE_POLICY", "audit").strip().lower()
if _SERVE_POLICY_MODE not in ("off", "audit", "enforce"):
    _SERVE_POLICY_MODE = "audit"


_metrics = _Metrics()


def create_app(
    model_name: str,
    applied_context: int,
    router,
    client,
    system_prompt: str,
    sessions_dir: Path,
    api_key: str = "",
    web_auth_enabled: bool = True,
    auth_session_hours: int = 168,
    auth_google_client_id: str = "",
    auth_cookie_secure: bool = False,
    rate_limit_requests: int = 60,
    rate_limit_window_s: float = 60.0,
    rate_limit_per_key: bool = False,
    trusted_proxies: list[str] | None = None,
    cors_origins: list[str] | None = None,
    enable_gzip: bool = True,
    enable_access_log: bool = False,
    config_path: Optional[Path] = None,
    workspace: Optional[Path] = None,
    profile_set: str = "default",
):
    """Cria e retorna o app FastAPI configurado.
    """
    _require_fastapi()

    import json
    import logging

    from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
    from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel as PydanticModel, Field, field_validator

    from .session_ids import InvalidSessionIdError, optional_session_id

    from .context_manager import ContextManager
    from .provider_profile import resolver_contexto_aplicado
    from .core.events import EventBus
    from .core.observability import AuditLog, RunTraceStore
    from .core.runtime.run_manager import RunManager
    from .core.runtime.session_manager import SessionManager
    from .session_store import SessionStore
    from .privacy import redact_text

    # UI defaults are intentionally fail-closed.  A malformed or unavailable
    # config must not turn internal execution details into chat output.
    _ui_settings = {
        "show_tool_calls": False,
        "show_tool_results": False,
        "show_debug_events": False,
        "redact_sensitive_data": True,
    }
    if isinstance(config_path, (str, bytes, Path)):
        try:
            from .config_loader import load_config

            _ui = load_config(config_path).ui
            for _key in _ui_settings:
                _ui_settings[_key] = bool(getattr(_ui, _key, _ui_settings[_key]))
        except Exception as _exc:  # noqa: BLE001 - safe defaults are sufficient
            logging.getLogger("bauer.server").debug(
                "ui privacy config unavailable: %s", redact_text(_exc)
            )

    _access_logger = logging.getLogger("bauer.access")
    _log = logging.getLogger("bauer.server")

    # --- schemas (definidas fora de qualquer função para Pydantic resolver corretamente) ---

    class SpeechRequest(PydanticModel):
        text: str = Field(..., min_length=1, max_length=100_000)

    class AuthSetupRequest(PydanticModel):
        email: str = Field(..., min_length=3, max_length=320)
        password: str = Field(..., min_length=12, max_length=1024)
        bootstrap_key: str = Field(..., min_length=1, max_length=4096)

    class AuthLoginRequest(PydanticModel):
        email: str = Field(..., min_length=3, max_length=320)
        password: str = Field(..., min_length=1, max_length=1024)

    class AuthRecoveryRequest(PydanticModel):
        email: str = Field(..., min_length=3, max_length=320)
        new_password: str = Field(..., min_length=12, max_length=1024)
        bootstrap_key: str = Field(..., min_length=1, max_length=4096)

    class AuthGoogleRequest(PydanticModel):
        credential: str = Field(..., min_length=1, max_length=16_384)
        bootstrap_key: str = Field(default="", max_length=4096)
        link: bool = False

    try:
        from .agent_loop_config import apply_max_tool_turns
        apply_max_tool_turns(str(config_path) if config_path else None)  # sprint 79
    except Exception as _turns_exc:  # noqa: BLE001 — mantém o default do motor
        _log.debug("max_tool_turns não aplicado: %s", _turns_exc)

    app = FastAPI(
        title="Bauer Agent Server",
        version="0.1.0",
        description="Bauer Agent como API REST. Modelos locais via Ollama.",
    )

    @app.exception_handler(InvalidSessionIdError)
    async def _invalid_session_id(_request: Request, exc: InvalidSessionIdError):
        # WEB-01: ID fora do formato (traversal, absoluto, separador, symlink
        # no store) é erro do cliente — nunca 500 e nunca chega ao LLM/run.
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    def _session_id_param(session_id: str | None) -> str | None:
        try:
            return optional_session_id(session_id)
        except InvalidSessionIdError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- middleware setup (ordem importa: outer-first em FastAPI) ----------------

    if cors_origins:
        from fastapi.middleware.cors import CORSMiddleware
        # Wildcard "*" e allow_credentials=True são incompatíveis pela spec CORS:
        # o navegador rejeita e o Starlette ecoa a origin em vez de "*".
        # Com wildcard, desabilita credentials para retornar "*" corretamente.
        _wildcard = "*" in cors_origins
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=not _wildcard,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    if enable_gzip:
        from fastapi.middleware.gzip import GZipMiddleware
        app.add_middleware(GZipMiddleware, minimum_size=1000)

    store = SessionStore(sessions_dir)
    from .server_shell_approval import ShellApprovalManager
    shell_approvals = ShellApprovalManager()
    runtime_root = sessions_dir.parent / "runtime"
    _web_auth = None
    if api_key and web_auth_enabled:
        from .web_auth import WebAuthService, WebAuthStore

        _web_auth = WebAuthService(
            WebAuthStore(runtime_root),
            bootstrap_key=api_key,
            session_hours=auth_session_hours,
            google_client_id=auth_google_client_id,
        )
    event_bus = EventBus(root=runtime_root)
    run_manager = RunManager(root=runtime_root, event_bus=event_bus)
    session_manager = SessionManager(root=runtime_root)
    from .core.policy import ApprovalManager
    approval_manager = ApprovalManager(root=runtime_root, event_bus=event_bus)
    audit_log = AuditLog(event_bus.store)
    trace_store = RunTraceStore(event_bus.store)
    from .core.runtime.autonomy import BudgetManager
    budget_manager = BudgetManager(root=runtime_root, event_bus=event_bus)

    # ── Bauer Kernel (Fase 12 / Sprint 6b) — ligado por default ─────────────
    #
    # Quando ligado, /chat passa a executar pelo Governance.execute() com um
    # EXECUTOR que envolve o motor de turno (run_agno_round), que tem o loop de
    # tool-calling/memória/skills). O Kernel reusa run_manager/event_bus/
    # approval_manager/budget_manager JÁ CONSTRUÍDOS acima — não duplica
    # estado. Quando explicitamente desligado (kernel.enabled=false), /chat
    # preserva o caminho legado para compatibilidade.
    # Wiring quebrado com a flag LIGADA derruba o boot (GovernanceWiringError) em
    # vez de subir um serve que afirma governar e não governa. Sem config_path
    # não há flag para ler — segue desligado, como antes.
    _kernel = None
    if config_path is not None:
        from .config_loader import load_config as _load_kernel_cfg
        from .agno_runtime import require_governance
        _kcfg = _load_kernel_cfg(config_path)

        def _compose_serve_kernel():
            from .agno_runtime import Governance
            from .agno_runtime import evaluator_from_config
            from .core.policy.engine import PolicyEngine
            from .core.runtime.resilience import RuntimeControl

            return Governance(
                runs=run_manager, bus=event_bus,
                policy=PolicyEngine(workspace=router.workspace, runtime_root=runtime_root),
                control=RuntimeControl(store=event_bus.store),
                approvals=approval_manager,
                # Ledger settlement is idempotent per run. Kernel records the
                # cumulative consumption of attempts; transport snapshots may
                # arrive later without reducing or duplicating that amount.
                budget=budget_manager,
                evaluator=evaluator_from_config(_kcfg, workspace=str(router.workspace)),
            )

        _kernel = require_governance(_kcfg, _compose_serve_kernel, label="bauer serve")

    from .tool_gateway_wiring import install_tool_gateway

    install_tool_gateway(
        app, sessions_dir=sessions_dir, run_manager=run_manager, kernel=_kernel,
        policy_rules_path=getattr(router, "_policy_rules_path", None),
    )

    # Preenchido depois do chat, que é quem executa as tarefas agendadas.
    _scheduled: dict[str, Any] = {}

    def _wire_router_to_serve(r) -> None:
        """Aponta o EventBus/policy_root de um ToolRouter para os DESTE serve.

        Sem isto, cada ToolRouter usa um EventBus próprio rooteado em
        `<workspace>.parent/runtime` (ToolRouter.__init__) — e todo tool call
        publica `tool.call.completed` nesse bus (tool_router._publish_tool_event).
        Para o router default o serve já sobrescrevia; para os routers de
        PROJETO (Fase 1) não sobrescrevia, então a atividade de tool dos turnos
        por-projeto ia pra um store diferente e sumia da Observabilidade/`/audit`
        do serve. Aplicar em TODO router (default + projeto) fecha esse buraco."""
        try:
            r._event_bus = event_bus  # type: ignore[attr-defined]
            r._policy_root = runtime_root  # type: ignore[attr-defined]
            # B0: liga a avaliação de policy no serve (allow/ask/deny auditáveis).
            # Modo controla o que "ask" faz — ver _SERVE_POLICY_MODE.
            r._policy_enabled = _SERVE_POLICY_MODE != "off"  # type: ignore[attr-defined]
            r._policy_mode = _SERVE_POLICY_MODE  # type: ignore[attr-defined]
            # Só os workers /stream e /loop ativam a espera via ContextVar.
            # Chamadas HTTP síncronas devolvem a solicitação pendente.
            r._wait_for_policy_approval = False  # type: ignore[attr-defined]
            r._scheduled_tasks = _scheduled.get("tasks")  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            from .logging_config import log_suppressed
            log_suppressed("serve.wire_router", exc)

    _wire_router_to_serve(router)

    # ── Router-por-projeto (Fase 1 do isolamento por projeto) ────────────────
    #
    # v1: todo projeto compartilha o MESMO llm_client/config do serve — só o
    # workspace muda (sandbox/policy/kanban/audit ficam confinados na pasta do
    # projeto). Modelo/policy por-projeto é uma fase futura.
    def _build_project_router(project_path: Path):
        from .commands._runtime import _build_router as _build_scoped_router
        from .config_loader import load_config as _load_cfg
        cfg = None
        if config_path is not None:
            try:
                cfg = _load_cfg(config_path)
            except Exception as exc:  # noqa: BLE001
                _log.debug("project router: falha ao carregar config: %s", exc)
        proj_router = _build_scoped_router(
            cfg, project_path,
            llm_client=getattr(router, "_llm_client", None),
        )
        _wire_router_to_serve(proj_router)  # eventos vão pro store do serve
        return proj_router

    from .project_routers import ProjectRouterCache
    project_router_cache = ProjectRouterCache(router, _build_project_router)

    def _resolve_chat_project(sid: "str | None", explicit_project_id: "str | None"):
        """Resolve ferramentas e contexto público sem criar sessão ou run."""
        from . import projects_registry as pr

        active_entry = None
        try:
            active_id = pr.get_active()
            active_entry = pr.get_project(active_id) if active_id else None
        except Exception as exc:  # noqa: BLE001
            _log.debug("project resolve: registry indisponível: %s", exc)
            active_id = None
        from .scheduled_tasks import NO_PROJECT

        pid = (explicit_project_id or "").strip() or None
        source = "explicit" if pid else "default"
        if pid == NO_PROJECT:
            pid, sid, active_id, active_entry = None, None, None, None
        if not pid and sid:
            try:
                existing = session_manager.get_session(sid)
                pid = (existing.state or {}).get("project_id") if existing else None
                if pid:
                    source = "session"
            except Exception as exc:  # noqa: BLE001
                _log.debug("project resolve: sessão indisponível: %s", exc)
        if not pid:
            pid = active_id
            if pid:
                source = "active"
        resolved_router = project_router_cache.get(pid)
        entry = None
        if pid and resolved_router is not router:
            try:
                entry = pr.get_project(pid)
            except Exception as exc:  # noqa: BLE001
                _log.debug("project resolve: metadados indisponíveis: %s", exc)

        def public_project(value):
            if not value:
                return None
            return {key: str(value[key]) for key in ("id", "name", "path")}

        warning = None
        if pid and resolved_router is router:
            source = "default"
            warning = "Não foi possível abrir o projeto solicitado. Este chat usa o workspace padrão."
        elif source == "session" and active_id and pid != active_id:
            warning = "Esta sessão mantém seu projeto original. Nova sessão usa o projeto ativo."
        return resolved_router, {
            "session_id": sid,
            "project": public_project(entry),
            "workspace": str(_effective_ws(resolved_router)),
            "source": source,
            "active_project": public_project(active_entry),
            "warning": warning,
        }

    def _resolve_project_router(sid: "str | None", explicit_project_id: "str | None"):
        resolved_router, context = _resolve_chat_project(sid, explicit_project_id)
        project = context["project"]
        return resolved_router, project["id"] if project else None

    def _current_system_prompt(active_router=None) -> str:
        """Refresh request-scoped prompt data such as current date/time.

        Anexa o estado da App Factory (projeto governado ativo, gate, docs
        pendentes) por-request, para o modelo conduzir o Spec-Driven Development
        pelo Desktop. Best-effort — ver plans/024.
        """
        effective_router = active_router if active_router is not None else router
        effective_workspace = _effective_ws(effective_router)
        try:
            from .agent import _build_system_prompt

            prompt = _build_system_prompt(effective_router)
        except Exception as exc:  # noqa: BLE001 — prompt refresh is best-effort
            _log.debug("system prompt refresh failed: %s", exc)
            prompt = system_prompt
        if effective_workspace is not None:
            prompt += f"\nWorkspace efetivo deste turno: {effective_workspace}. Use esta pasta para consultar o projeto.\n"
            try:
                from . import app_factory as _af
                prompt += _af.system_prompt_section(effective_workspace)
            except Exception as exc:  # noqa: BLE001 — factory failure keeps workspace context
                _log.debug("app factory prompt failed: %s", exc)
        return prompt

    def _new_context(active_router=None) -> ContextManager:
        # Le do _state, nao da closure do boot: o contexto muda junto com o
        # modelo. `provider` tambem passa a ser informado — sem ele o
        # ContextManager caia no default "ollama" para escolher a janela de
        # fallback, o que so nao doia porque applied_context era truthy.
        from .core.context import ContextBuilder

        ctx, _ = (
            ContextBuilder(applied_context=int(_state["applied_context"]),
                           provider=str(_state["provider"] or "ollama"))
            .instrucao("seguranca", _current_system_prompt(active_router))
            .montar())
        # Sprint 70: diretivas aprovadas + fatos consolidados do workspace
        # efetivo deste turno, relidos a cada payload (revogar vale no próximo).
        from .memory_injection import attach_workspace_memory
        attach_workspace_memory(
            ctx, _effective_ws(active_router if active_router is not None else router),
        )
        return ctx

    def _project_brief_block(effective_workspace: Path) -> "str | None":
        """(B) Auto-carrega o PROJECT.md do projeto como brief/convenções do turno.

        Cabeçalho com teto (não o arquivo inteiro — é pago a cada turno e
        modelos fracos sofrem com prompt longo; mesma razão do cap de skill).
        Se truncar, aponta o read_file pro resto (barato, está na sandbox).
        Enquadrado como REGRA a seguir (≠ memória, que é referência). Pula o
        placeholder auto-gerado pelo `bauer project init` (sem conteúdo real)."""
        try:
            pf = Path(effective_workspace) / "PROJECT.md"
            if not pf.is_file():
                return None
            text = pf.read_text(encoding="utf-8", errors="replace").strip()
            # Placeholder do `bauer project init` (descrição vazia) → não injeta.
            if not text or len(text) < 40 or "Sem descricao." in text:
                return None
            truncated = len(text) > _PROJECT_BRIEF_CAP
            head = text[:_PROJECT_BRIEF_CAP].rstrip()
            note = (
                "\n\n(PROJECT.md continua — use `read_file` com path 'PROJECT.md' "
                "para ver o restante.)" if truncated else ""
            )
            return (
                "<projeto-brief>\n"
                "[Contexto e convenções deste projeto (PROJECT.md). SIGA-AS ao "
                "trabalhar aqui, salvo instrução explícita em contrário.]\n"
                f"{head}{note}\n"
                "</projeto-brief>"
            )
        except Exception as exc:  # noqa: BLE001 — brief é auxílio; nunca quebra o turno
            _log.debug("project brief injection failed: %s", exc)
            return None

    def _memory_context_block(message: str, effective_workspace: Path) -> "str | None":
        """(A) Prefetch de memória do projeto — paridade com o CLI.

        Busca decisões passadas (decisions.db) + sessões similares, ambas já
        escopadas na pasta do projeto (Fase 1), e devolve o bloco
        <memory-context> pronto. O serve não fazia isso — toda a memória do
        projeto era invisível pro chat web. Desligável via
        BAUER_SERVE_MEMORY_PREFETCH=0 (roda síncrono no request; ver constante)."""
        if not _MEMORY_PREFETCH_ENABLED:
            return None
        try:
            from .memory_context import prefetch_memory_context

            return prefetch_memory_context(message, str(effective_workspace))
        except Exception as exc:  # noqa: BLE001 — memória é auxílio; nunca quebra o turno
            _log.debug("memory prefetch failed: %s", exc)
            return None

    def _resolve_request_context(message: str, effective_workspace: Path | None) -> dict:
        resolved: dict = {"agent_id": "", "agent": None, "skill": None}
        try:
            from .agent_registry import match_agents, merged_specialist_pool, resolve_user_agents_path

            agent = match_agents(message, merged_specialist_pool(resolve_user_agents_path()))
            if agent is not None:
                resolved["agent_id"] = agent.name
                resolved["agent"] = agent
        except Exception as exc:
            _log.debug("agent match failed: %s", exc)
        try:
            from .skill_match import match_skill

            resolved["skill"] = match_skill(message)
        except Exception as exc:
            _log.debug("skill match failed: %s", exc)
        if effective_workspace is not None:
            resolved["project_brief"] = _project_brief_block(effective_workspace)
            resolved["memory_context"] = _memory_context_block(message, effective_workspace)
        return resolved

    def _apply_request_context(ctx: ContextManager, resolved: dict) -> None:
        # Ordem: brief estável do projeto → especialista → skill → memória
        # (referência). Os mais "sempre-ligados"
        # e estáveis primeiro.
        project_brief = resolved.get("project_brief")
        if project_brief:
            ctx.add_ephemeral_system(project_brief)
        agent = resolved.get("agent")
        if agent is not None:
            ctx.add_ephemeral_system(
                "<agent-especialista>\n"
                f"[Agent '{agent.name}' selecionado automaticamente para este turno.]\n"
                f"{agent.system}\n"
                "</agent-especialista>"
            )
        skill = resolved.get("skill")
        if skill is not None:
            try:
                from .skill_match import skill_injection_block

                ctx.add_ephemeral_system(skill_injection_block(skill))
            except Exception as exc:
                _log.debug("skill injection failed: %s", exc)
        memory_context = resolved.get("memory_context")
        if memory_context:
            ctx.add_ephemeral_system(memory_context)

    def _run_input(message: str, endpoint: str, resolved: dict) -> dict:
        payload = {"message": message, "endpoint": endpoint}
        if resolved.get("agent_id"):
            payload["selected_agent"] = resolved["agent_id"]
        skill = resolved.get("skill")
        if skill is not None:
            payload["selected_skill"] = getattr(skill, "name", "")
            payload["selected_skill_score"] = getattr(skill, "score", None)
        if resolved.get("project_id"):
            # Runs continuam GLOBAIS (não uma lista por projeto) — só marcadas
            # com o project_id pra permitir filtrar depois na Observabilidade.
            payload["project_id"] = resolved["project_id"]
        return payload

    def _publish_selected_skill(run_id: str, session_id: str, agent_id: str, resolved: dict) -> None:
        skill = resolved.get("skill")
        if skill is None:
            return
        event_bus.publish(
            "skill.selected",
            run_id=run_id,
            session_id=session_id,
            agent_id=agent_id,
            skill_id=getattr(skill, "name", ""),
            status="selected",
            data={
                "score": getattr(skill, "score", None),
                "source": getattr(skill, "source", ""),
            },
        )

    def _format_server_response(response: str) -> str:
        text = str(response or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        while "\n\n\n" in text:
            text = text.replace("\n\n\n", "\n\n")
        return redact_text(text) if _ui_settings["redact_sensitive_data"] else text

    def _public_tool_log(tool_log: list[dict] | None) -> list[dict]:
        """Optional development diagnostics, never raw by default."""
        if not _ui_settings["show_tool_calls"]:
            return []
        result_visible = _ui_settings["show_tool_results"]
        return [
            {
                "tool": str(item.get("tool", "")),
                "result": (
                    redact_text(str(item.get("result", "")))
                    if result_visible else ""
                ),
            }
            for item in (tool_log or [])
            if isinstance(item, dict)
        ]

    class _TurnCostRecorder:
        """Sink do cost_meter para um turno do serve.

        o motor reporta cada LLM call em report_llm_cost; sem um sink
        instalado o serve nunca registrava custo/tokens — a Observabilidade e
        o budget do painel ficavam eternamente em zero. Cada call vira uma
        linha no cost_history.jsonl e o total do turno alimenta o ledger de
        budget (BudgetManager) + cost_estimate da run."""

        def __init__(self, session_id: str):
            self.session_id = session_id
            self.total_usd = 0.0
            self.prompt_tokens = 0
            self.completion_tokens = 0
            self.calls = 0
            self.usage_known = True

        def __call__(self, provider: str, model: str, usage: dict, cost_usd: float) -> None:
            self.total_usd += float(cost_usd or 0.0)
            self.calls += 1
            from .usage_pricing import _PROVIDERS_SEM_CUSTO
            self.usage_known = self.usage_known and (
                bool(usage) or float(cost_usd or 0.0) > 0 or provider in _PROVIDERS_SEM_CUSTO
            )
            if isinstance(usage, dict):
                for field, alias in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
                    value = usage.get(field, usage.get(alias, 0))
                    if isinstance(value, (int, float)):
                        setattr(self, field, getattr(self, field) + int(value))
            try:
                from .cost_tracker import record_llm_usage
                record_llm_usage(self.session_id, provider, model, usage, cost_usd)
            except Exception:
                pass

    def _record_turn_budget(recorder: "_TurnCostRecorder", run_id: str, agent_id: str) -> None:
        try:
            budget_manager.record_run_cost(
                run_id=run_id, agent_id=agent_id, cost_usd=recorder.total_usd,
            )
        except Exception as exc:  # noqa: BLE001 — medição nunca derruba o turno
            _log.debug("budget record falhou: %s", exc)

    def _runtime_metrics_snapshot() -> dict:
        runs = run_manager.list_runs()
        events = event_bus.list_events()
        approvals = approval_manager.list()
        return {
            "runs_total": len(runs),
            "runs_active": sum(1 for run in runs if run.status in {"queued", "running", "waiting_approval"}),
            "runs_failed_total": sum(1 for run in runs if run.status == "failed"),
            "approvals_pending": sum(1 for approval in approvals if approval.status == "pending"),
            "policy_denied_total": sum(
                1
                for event in events
                if event.event_type == "policy.evaluated" and event.status == "deny"
            ),
            "skill_executions_total": sum(1 for event in events if event.event_type == "skill.executed"),
            "agent_runtime_adapter_calls_total": sum(1 for event in events if event.event_type == "run.created"),
        }

    # Detecta provider inicial pelo atributo _provider ou, como fallback, pela URL do host.
    def _detect_provider(c) -> str:
        # Só aceita _provider quando é string não-vazia (evita falsos truthy,
        # ex: atributos auto-criados de mocks/proxies).
        p = getattr(c, "_provider", "")
        if isinstance(p, str) and p:
            return p
        host = getattr(c, "host", "")
        host = host.lower() if isinstance(host, str) else ""
        for kw in ("openrouter", "groq", "mistral", "deepseek", "together", "openai",
                   "anthropic", "xai", "github", "opencode", "gemini"):
            if kw in host:
                return kw
        if hasattr(c, "list_models"):  # OllamaClient
            return "ollama"
        return ""

    def _boot_provider() -> str:
        """Provider do config quando há um; o endereço do cliente é só o plano B.

        Pelo endereço, o login do ChatGPT e endpoints próprios passariam por Ollama.
        """
        if config_path is not None and Path(config_path).exists():
            try:
                from .config_loader import load_config
                return str(load_config(config_path).model.provider or "") or _detect_provider(client)
            except Exception:  # noqa: BLE001 — config ilegível já é avisado em outro ponto
                _log.debug("provider do config indisponível", exc_info=True)
        return _detect_provider(client)

    # Estado mutável do modelo ativo e client (permite troca em runtime via /models/switch)
    _state = {
        "model": model_name,
        "client": client,
        "provider": _boot_provider(),
        # Contexto MORA no _state, não mais numa closure imutável do boot: ele
        # muda junto com o modelo (ver `resolver_contexto_aplicado`).
        "applied_context": applied_context,
        "auto": False,  # troca por complexidade; resolvido junto com o roteador
    }

    # ── Garantia `--local` (sprint 62, WEB-03) ───────────────────────────────
    # `profile_set='local'` é o `bauer serve --local`: a CLI recusa subir se
    # algo apontar para a nuvem, e esta é a mesma promessa DEPOIS do boot.
    # Toda porta que troca ou constrói client — /models/switch, restauração do
    # modelo salvo, seleção automática pós-OAuth, fallback e roteamento por
    # tier — passa por `_provider_allowed` ANTES de mutar `_state`.
    _local_only = profile_set == "local"

    def _local_cfg():
        if config_path is None:
            return None
        try:
            from .config_loader import load_config as _load_local_cfg

            return _load_local_cfg(config_path)
        except Exception as exc:  # noqa: BLE001 - sem config, `custom` falha fechado
            _log.debug("local guard config unavailable: %s", exc)
            return None

    def _provider_allowed(provider: str) -> bool:
        if not _local_only:
            return True
        from .model_router import provider_e_local

        return provider_e_local(provider, _local_cfg())

    _model_state_file = runtime_root / "serve-model-state.json"
    try:
        _saved_model_state = json.loads(_model_state_file.read_text(encoding="utf-8"))
        if (_saved_model_state.get("provider") and _saved_model_state.get("model")
                and not _provider_allowed(str(_saved_model_state["provider"]))):
            _log.warning("--local: seleção salva %s/%s ignorada (provider não é local)",
                         _saved_model_state.get("provider"), _saved_model_state.get("model"))
        elif _saved_model_state.get("provider") and _saved_model_state.get("model"):
            saved_provider = str(_saved_model_state["provider"])
            saved_model = str(_saved_model_state["model"])
            if config_path is not None:
                try:
                    from .auxiliary_client import _build_client_for_provider
                    from .config_loader import load_config

                    restored_client = _build_client_for_provider(
                        saved_provider, saved_model, load_config(config_path)
                    )
                    if restored_client is not None:
                        _state["client"] = restored_client
                except Exception as exc:  # noqa: BLE001 — retain boot fallback
                    _log.warning("saved model restore failed: %s", exc)
            _state["provider"] = saved_provider
            _state["model"] = saved_model
            if config_path is not None:
                try:
                    from .config_loader import load_config

                    requested_context = int(load_config(config_path).model.requested_context)
                    _state["applied_context"] = resolver_contexto_aplicado(
                        saved_provider, requested_context
                    )
                except (AttributeError, TypeError, ValueError, OSError) as exc:
                    _log.debug("saved model context restore failed: %s", exc)
    except (OSError, ValueError, AttributeError):
        _log.debug("saved model selection is unavailable")

    def _chat_activity_snapshot(session_id: str, run_id: str) -> dict[str, Any] | None:
        from .server_activity import build_chat_activity
        try:
            return build_chat_activity(run_manager, event_bus, session_id, run_id=run_id)
        except Exception:
            _log.debug("chat activity snapshot unavailable", exc_info=True)
            return None  # An unavailable snapshot must not claim there are no tasks.

    def _publish_agno_activity(event: dict[str, Any]) -> None:
        kind = event.get("event", "")
        member_tool = kind in {"tool.call.requested", "tool.call.completed", "tool.call.failed"} and (
            event.get("agent_id") and event.get("data", {}).get("member_event")
        )
        if not (kind.startswith("agent.") or kind == "task.delegated" or member_tool):
            return
        event_bus.publish(kind, **{key: event.get(key) for key in
                          ("run_id", "session_id", "agent_id", "tool_name", "status", "data")})

    def _agno_targets(cfg: Any, route: Any, model: str) -> tuple[str, list[tuple[str, str]]]:
        """(provider, fallbacks) do turno; sob ``--local`` só entram os locais."""
        from .core.runtime.agno_turn import fallback_targets

        provider = str((route.provider if route is not None else "")
                       or _state["provider"] or cfg.model.provider)
        return provider, fallback_targets(cfg, (provider, model), local=_local_only)

    def _run_agno_turn(
        ctx: Any, active_router: Any, turn_client: Any, turn_model: str, route: Any,
        *, session_id: str, run_id: str, agent_id: str, on_event: Any | None = None,
        on_model: Any | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Turno do chat pelo Agno: ``(resposta, tool_log)``.

        O histórico é o da sessão do Bauer (``ctx``), que volta com a resposta e
        as ferramentas do turno.
        """
        from .config_loader import config_do_turno
        from .core.runtime.agno_turn import run_agno_round

        cfg = config_do_turno(config_path, _state["provider"], turn_model)
        provider, fallbacks = _agno_targets(cfg, route, turn_model)

        def reserve(position: int, _exc: Exception) -> None:
            """O reserva que assumiu aparece no chat e na Observabilidade."""
            data = dict(zip(("provider", "model"), fallbacks[position - 1], strict=True))
            event_bus.publish("model.fallback.selected", run_id=run_id, session_id=session_id,
                              agent_id=agent_id, status="fallback", data=data)
            if on_model is not None:
                on_model(data)

        def for_agent(name: str) -> tuple[Any, str] | None:
            own = _agent_choice(name)
            return (own[1], own[2]) if own else None

        token = model_selection.TURN_MODEL.set(
            model_selection.TurnModel(turn_client, turn_model, for_agent))
        try:
            response, tool_log = run_agno_round(
                cfg, active_router, ctx, provider=provider, model=turn_model, fallbacks=fallbacks,
                run_id=run_id, session_id=session_id, agent_id=agent_id, user_id="serve-user",
                runtime_root=runtime_root, event_bus=event_bus, chatgpt_client=turn_client,
                adapter_extra={"runtime_policy_mode": _SERVE_POLICY_MODE,
                               "activity_sink": _publish_agno_activity, "event_sink": on_event},
                on_fallback=reserve,
            )
        finally:
            model_selection.TURN_MODEL.reset(token)
        current_run = run_manager.get_run(run_id)
        if current_run is not None and (
            current_run.status == "cancelled"
            or (current_run.status == "failed" and current_run.error != "stream turn timeout")
        ):
            raise RuntimeError(f"Execução encerrada: {current_run.status}")
        return response, tool_log

    # ── Roteamento por-turno (Fase 12 / Sprint 34c) — opt-in ──────────────────
    # Quando model.router_enabled=True e há profiles, cada turno escolhe o modelo
    # do tier (fast/balanced/coding/heavy) via classify_task heurístico. CONSERVADOR:
    # tier sem profile, provider sem client, ou qualquer falha → cai no modelo
    # primário (_state). Nunca degrada silenciosamente para um modelo fraco.
    _router_enabled = False
    _router_profiles: dict = {}
    _router_cfg = None
    try:
        if config_path is not None:
            from .config_loader import load_config as _load_cfg
            from .model_router import profiles_from_config
            _router_cfg = _load_cfg(config_path)
            _router_enabled = bool(getattr(_router_cfg.model, "router_enabled", False)) or bool(
                getattr(getattr(_router_cfg, "decision", None), "jev_enabled", False)
            )
            # `profile_set='local'` lê `model.profiles_local` — é como o
            # `--local` do serve mantém o roteamento e só troca o destino.
            _router_profiles = profiles_from_config(_router_cfg,
                                                    conjunto=profile_set)
    except Exception as exc:  # noqa: BLE001
        _log.debug("router config load failed: %s", exc)
    _profile_clients: dict = {}  # provider → client (cache)

    def _client_for_profile(provider: str):
        """Client para o provider do profile. Reusa o default se mesmo provider;
        senão constrói e cacheia. None em falha (caller cai no default)."""
        if not provider or provider == _state["provider"]:
            return _state["client"]
        if not _provider_allowed(provider):
            _log.warning("--local: profile com provider '%s' ignorado (não é local)", provider)
            return None
        if provider in _profile_clients:
            return _profile_clients[provider]
        try:
            from .commands._runtime import _build_client as _bc
            from .config_loader import BauerConfig
            from .env_loader import apply_env_to_config
            raw = _router_cfg.model_dump()
            raw["model"]["provider"] = provider
            vcfg = BauerConfig(**raw)
            apply_env_to_config(vcfg)
            c = _bc(vcfg)
            _profile_clients[provider] = c
            return c
        except Exception as exc:  # noqa: BLE001
            _log.debug("build profile client failed (%s): %s", provider, exc)
            return None

    from . import model_selection

    _auto_available = _router_enabled and bool(_router_profiles)
    _saved_auto = model_selection.chat_auto(runtime_root)
    _state["auto"] = _auto_available and (_saved_auto if _saved_auto is not None else True)

    def _save_selection() -> None:
        try:
            model_selection.save_chat_selection(
                runtime_root, _state["provider"], _state["model"],
                auto=_state["auto"] if _auto_available else None)
        except OSError as exc:
            _log.warning("model selection persistence failed: %s", exc)

    def _renew_chatgpt_client() -> None:
        """Login vencido ou trocado: sem isto o turno cairia calado na reserva paga."""
        if _state["provider"] == "openai":
            current = _state["client"]
        else:
            current = _profile_clients.get("openai")
        held = getattr(current, "_access_token", None)
        if not isinstance(held, str) or not held or config_path is None:
            return
        try:
            from .auth import AuthManager
            from .auxiliary_client import _build_client_for_provider
            from .config_loader import load_config

            token = AuthManager().store.load("openai")
            if token is None or (token.access_token == held and not token.is_expired):
                return
            renewed = _build_client_for_provider("openai", _state["model"], load_config(config_path))
        except Exception as exc:  # noqa: BLE001 - o turno segue com o cliente atual
            _log.warning("ChatGPT login renewal failed: %s", type(exc).__name__)
            return
        if renewed is None:
            return
        if _state["provider"] == "openai":
            _state["client"] = renewed
        else:
            _profile_clients["openai"] = renewed

    def _agent_choice(agent_id: str) -> tuple[str, Any, str] | None:
        """(provider, client, modelo) escolhidos no painel para o agente."""
        pair = model_selection.agent_models(runtime_root).get(agent_id)
        chosen = _client_for_profile(pair[0]) if pair else None
        return (pair[0], chosen, pair[1]) if pair and chosen is not None else None

    def _resolve_turn_model(message: str, session_id: str | None = None, agent_id: str = ""):
        """(client, model, decision). Escolha do agente > automático > modelo do chat."""
        _renew_chatgpt_client()
        own = _agent_choice(agent_id)
        if own is not None:
            from .model_router import RouteDecision

            return own[1], own[2], RouteDecision(
                task_type="agent", complexity="", profile="agente", provider=own[0], model=own[2],
                reason=f"modelo escolhido para {agent_id}", source="agent")
        if not _state["auto"]:
            return _state["client"], _state["model"], None
        try:
            from .routing_runtime import decide_route
            d = decide_route(
                message,
                _router_profiles,
                _router_cfg,
                workspace=workspace,
                session_id=session_id,
            )
        except Exception:  # noqa: BLE001
            return _state["client"], _state["model"], None
        if not d.model:
            return _state["client"], _state["model"], None  # tier sem profile → default
        c = _client_for_profile(d.provider)
        if c is None:
            return _state["client"], _state["model"], None  # sem client → default
        return c, d.model, d

    def _publish_route(run_id: str, sid: str, agent_id: str, decision) -> None:
        if decision is None:
            return
        try:
            from .routing_runtime import route_event_data
            event_bus.publish(
                "model.route.selected",
                run_id=run_id, session_id=sid, agent_id=agent_id,
                status=decision.profile, message=decision.reason,
                data=route_event_data(decision),
            )
        except Exception as exc:  # noqa: BLE001
            from .logging_config import log_suppressed
            log_suppressed("serve.publish_route", exc)

    # Rate limiter (desativado se rate_limit_requests <= 0)
    _limiter = _RateLimiter(
        max_requests=rate_limit_requests,
        window_s=rate_limit_window_s,
    )
    # O painel aberto consulta sozinho: com a cota comum, as telas se bloqueavam e
    # bloqueavam o próximo pedido do usuário. Só vale para leitura com login válido.
    _panel_limiter = _RateLimiter(max_requests=rate_limit_requests * 10, window_s=rate_limit_window_s)
    # Setup/login/recovery merecem um bucket próprio e mais restritivo; não
    # compartilham cota com /health nem podem ser liberados por rate_limit=0.
    _auth_limiter = _RateLimiter(max_requests=10, window_s=300.0)
    _trusted_redes, _trusted_coringa = _parse_trusted_proxies(trusted_proxies)
    # Aviso único (não a cada request) para quem está atrás de proxy sem
    # configurar: o rate limit passa a agrupar TODO mundo no IP do proxy —
    # seguro, porém restritivo demais. Melhor gritar do que degradar calado.
    _xff_avisado = {"feito": False}

    static_dir = Path(__file__).parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

        # A SPA buildada (Vite) referencia seus chunks em /assets/* a partir da
        # raiz — monta esse diretório direto para o index.html servido em "/"
        # encontrar JS/CSS/fontes (sem isso a página fica em branco: 404 nos assets).
        assets_dir = static_dir / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

        @app.get("/", include_in_schema=False)
        def web_ui():
            return FileResponse(static_dir / "index.html", headers={"Cache-Control": "no-store"})

    # --- auth + rate limit -------------------------------------------------------

    def _get_client_ip(request: Request) -> str:
        """IP real do cliente — só confia em X-Forwarded-For de proxy conhecido.

        Ver `_client_ip_from` para o porquê e o algoritmo. Configure em
        config.yaml: `serve.trusted_proxies: ["10.0.0.0/8"]` (ou `["*"]` se o
        serve só for alcançável através do proxy).
        """
        peer = request.client.host if request.client else ""
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded and not _trusted_redes and not _trusted_coringa and not _xff_avisado["feito"]:
            _xff_avisado["feito"] = True
            _access_logger.warning(
                "X-Forwarded-For recebido de %s mas serve.trusted_proxies esta vazio: "
                "o header sera IGNORADO (ele e escolhido pelo cliente, e confiar nele "
                "sem lista de proxies torna o rate limit contornavel). O limite passa a "
                "valer por IP do proxy, agrupando todos os clientes. Configure "
                "serve.trusted_proxies: [\"<cidr-do-proxy>\"] — ou [\"*\"] se o serve so "
                "for alcancavel atraves dele.",
                peer,
            )
        return _client_ip_from(peer, forwarded, _trusted_redes, _trusted_coringa)

    def _extract_incoming_key(request: Request) -> str:
        return (
            request.headers.get("X-API-Key")
            or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        )

    def _rate_limit_key(request: Request) -> str:
        if rate_limit_per_key:
            k = _extract_incoming_key(request)
            return f"key:{k}" if k else _get_client_ip(request)
        return _get_client_ip(request)

    _SESSION_COOKIE = "bauer_session"
    _CSRF_COOKIE = "bauer_csrf"

    def _session_from_request(request: Request):
        if _web_auth is None:
            return None
        return _web_auth.authenticate(request.cookies.get(_SESSION_COOKIE, ""))

    def _is_panel_read(request: Request) -> bool:
        if request.method not in {"GET", "HEAD"} or request.url.path == "/stream":
            return False
        if _web_auth is None or not request.cookies.get(_SESSION_COOKIE):
            return False
        # A cota vem antes do login: cookie inventado não pode consultar o banco sem limite.
        return _panel_limiter.is_allowed(f"panel:{_get_client_ip(request)}") and _session_from_request(request) is not None

    def _csrf_required(request: Request) -> bool:
        return request.method.upper() not in {"GET", "HEAD", "OPTIONS"} or request.url.path == "/stream"

    def _verify_session_csrf(request: Request, session) -> None:
        if _web_auth is None:
            raise HTTPException(status_code=401, detail="Sessão inválida.")
        header = request.headers.get("X-CSRF-Token", "")
        cookie = request.cookies.get(_CSRF_COOKIE, "")
        if not header or not cookie or not hmac.compare_digest(header, cookie):
            raise HTTPException(status_code=403, detail="Token CSRF inválido ou ausente.")
        try:
            _web_auth.require_csrf(session, header)
        except Exception as exc:
            from .web_auth import WebAuthError

            if isinstance(exc, WebAuthError):
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            raise

    def _auth_rate_limit(request: Request) -> None:
        key = f"auth:{_get_client_ip(request)}"
        if not _auth_limiter.is_allowed(key):
            retry = _auth_limiter.retry_after(key)
            raise HTTPException(
                status_code=429,
                detail=f"Muitas tentativas de autenticação. Tente novamente em {retry:.0f}s.",
                headers={"Retry-After": str(int(retry) + 1)},
            )

    def _raise_auth_error(exc: Exception) -> None:
        from .web_auth import (
            AuthValidationError,
            GoogleNotConfiguredError,
            InvalidBootstrapError,
            InvalidCredentialsError,
            SetupAlreadyCompleteError,
            SetupRequiredError,
            WebAuthError,
        )

        if isinstance(exc, AuthValidationError):
            status_code = 400
        elif isinstance(exc, (SetupAlreadyCompleteError, SetupRequiredError)):
            status_code = 409
        elif isinstance(exc, GoogleNotConfiguredError):
            status_code = 503
        elif isinstance(exc, (InvalidBootstrapError, InvalidCredentialsError)):
            status_code = 401
        elif isinstance(exc, WebAuthError):
            status_code = 401
        else:
            raise exc
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc

    def _session_response(credentials, *, status_code: int = 200):
        max_age = max(60, int(credentials.expires_at - time.time()))
        response = JSONResponse(
            status_code=status_code,
            content={
                "authenticated": True,
                "user": credentials.admin.public_dict(),
                "expires_at": credentials.expires_at,
            },
        )
        response.set_cookie(
            _SESSION_COOKIE,
            credentials.token,
            max_age=max_age,
            path="/",
            secure=auth_cookie_secure,
            httponly=True,
            samesite="lax",
        )
        response.set_cookie(
            _CSRF_COOKIE,
            credentials.csrf_token,
            max_age=max_age,
            path="/",
            secure=auth_cookie_secure,
            httponly=False,
            samesite="lax",
        )
        return response

    # NOTA: aqui existia um `_check_rate_limit()` que nunca era chamado —
    # duplicava a lógica já aplicada no `_metrics_middleware`. Duas cópias da
    # mesma regra é convite para divergirem (uma sendo corrigida e a outra não).
    # O middleware é o único ponto de enforcement, e vale para TODA rota.

    def _verify_key(request: Request) -> None:
        if not api_key:
            return
        incoming = _extract_incoming_key(request)
        if hmac.compare_digest(incoming or "", api_key):
            request.state.auth_method = "api_key"
            return
        session = _session_from_request(request)
        if session is None:
            raise HTTPException(status_code=401, detail="Autenticação inválida ou ausente.")
        if _csrf_required(request):
            _verify_session_csrf(request, session)
        request.state.auth_method = "session"
        request.state.web_admin = session.admin

    @app.get("/auth/state")
    def auth_state(request: Request):
        if _web_auth is None:
            return {
                "enabled": False,
                "api_key_required": bool(api_key),
                "setup_required": False,
                "authenticated": False,
                "google_enabled": False,
                "google_client_id": "",
                "user": None,
            }
        session = _session_from_request(request)
        return {
            "enabled": True,
            "api_key_required": True,
            "setup_required": _web_auth.setup_required,
            "authenticated": session is not None,
            "google_enabled": bool(_web_auth.google_client_id),
            "google_client_id": _web_auth.google_client_id,
            "user": session.admin.public_dict() if session else None,
        }

    @app.post("/auth/setup")
    def auth_setup(body: AuthSetupRequest, request: Request):
        if _web_auth is None:
            raise HTTPException(status_code=404, detail="Autenticação web desabilitada.")
        _auth_rate_limit(request)
        try:
            credentials = _web_auth.setup_local(
                email=body.email,
                password=body.password,
                bootstrap_key=body.bootstrap_key,
            )
        except Exception as exc:
            _raise_auth_error(exc)
        return _session_response(credentials, status_code=201)

    @app.post("/auth/login")
    def auth_login(body: AuthLoginRequest, request: Request):
        if _web_auth is None:
            raise HTTPException(status_code=404, detail="Autenticação web desabilitada.")
        _auth_rate_limit(request)
        try:
            credentials = _web_auth.login(email=body.email, password=body.password)
        except Exception as exc:
            _raise_auth_error(exc)
        return _session_response(credentials)

    @app.post("/auth/recover")
    def auth_recover(body: AuthRecoveryRequest, request: Request):
        if _web_auth is None:
            raise HTTPException(status_code=404, detail="Autenticação web desabilitada.")
        _auth_rate_limit(request)
        try:
            credentials = _web_auth.recover(
                email=body.email,
                new_password=body.new_password,
                bootstrap_key=body.bootstrap_key,
            )
        except Exception as exc:
            _raise_auth_error(exc)
        return _session_response(credentials)

    @app.post("/auth/google")
    def auth_google(body: AuthGoogleRequest, request: Request):
        if _web_auth is None:
            raise HTTPException(status_code=404, detail="Autenticação web desabilitada.")
        _auth_rate_limit(request)
        try:
            if body.link:
                session = _session_from_request(request)
                if session is None:
                    raise HTTPException(status_code=401, detail="Sessão inválida.")
                _verify_session_csrf(request, session)
                credentials = _web_auth.link_google(
                    session_token=request.cookies.get(_SESSION_COOKIE, ""),
                    credential=body.credential,
                )
            else:
                credentials = _web_auth.login_google(
                    credential=body.credential,
                    bootstrap_key=body.bootstrap_key,
                )
        except HTTPException:
            raise
        except Exception as exc:
            _raise_auth_error(exc)
        return _session_response(credentials)

    @app.post("/auth/logout")
    def auth_logout(request: Request):
        if _web_auth is None:
            raise HTTPException(status_code=404, detail="Autenticação web desabilitada.")
        session = _session_from_request(request)
        if session is None:
            raise HTTPException(status_code=401, detail="Sessão inválida.")
        _verify_session_csrf(request, session)
        _web_auth.logout(request.cookies.get(_SESSION_COOKIE, ""))
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(_SESSION_COOKIE, path="/", secure=auth_cookie_secure, httponly=True, samesite="lax")
        response.delete_cookie(_CSRF_COOKIE, path="/", secure=auth_cookie_secure, httponly=False, samesite="lax")
        return response

    # --- endpoints --------------------------------------------------------------

    # Provider name for metrics labels
    _provider_name = getattr(client, "_provider", None) or (
        "ollama" if hasattr(client, "host") and "ollama" in getattr(client, "host", "").lower()
        else "openai"
    )

    # Reset metrics on app start
    _metrics.__init__()

    @app.middleware("http")
    async def _metrics_middleware(request, call_next):
        _metrics.requests_total += 1
        from .server_observability import apply_security_headers, request_id

        request_id_value = request_id(request.headers.get("X-Request-ID"))

        def _finalize(response):
            response.headers["X-Request-ID"] = request_id_value
            apply_security_headers(response)
            return response

        # Global rate limit (applies to every route, even /health)
        if _limiter.max_requests > 0 and not _is_panel_read(request):
            from fastapi.responses import JSONResponse
            key = _rate_limit_key(request)
            if not _limiter.is_allowed(key):
                retry = _limiter.retry_after(key)
                _metrics.rate_limited_total += 1
                return _finalize(JSONResponse(
                    status_code=429,
                    content={"detail": f"Rate limit excedido. Tente novamente em {retry:.0f}s."},
                    headers={"Retry-After": str(int(retry) + 1)},
                ))

        t0 = time.monotonic()
        try:
            response = await call_next(request)
        except RuntimeError as exc:
            # Cliente desconectou no meio da resposta (típico em SSE: aba
            # fechada, Ctrl+C no curl). O BaseHTTPMiddleware do Starlette
            # levanta "No response returned." nesse caso — não é erro do
            # servidor, é o cliente que foi embora. Antes isso subia como
            # exceção não tratada: traceback completo no log a CADA
            # desconexão, e a métrica da requisição nunca era contabilizada.
            if "No response returned" not in str(exc):
                raise
            _metrics.client_disconnects_total += 1
            from .logging_config import log_suppressed
            log_suppressed("server.client_disconnect", exc)
            from starlette.responses import Response as _Resp
            # 499 (nginx): cliente fechou a conexão. Nada é enviado — a
            # conexão já morreu; o status existe só para o log/métrica.
            return _Resp(status_code=499)
        if response.status_code >= 500:
            _metrics.requests_errors += 1
        if response.status_code == 429:
            _metrics.rate_limited_total += 1
        if enable_access_log:
            elapsed_ms = (time.monotonic() - t0) * 1000
            record = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round(elapsed_ms, 1),
                "request_id": request_id_value,
                "client_ip": _get_client_ip(request),
                "user_agent": request.headers.get("User-Agent", ""),
            }
            _access_logger.info(json.dumps(record))
        return _finalize(response)

    @app.get("/health")
    def health():
        return {"status": "ok", "model": _state["model"]}

    @app.get("/readyz")
    def readyz(_: None = Depends(_verify_key)):
        from .server_observability import runtime_ready

        ready, detail = runtime_ready(runtime_root)
        if not ready:
            raise HTTPException(status_code=503, detail=detail)
        return {"status": "ready"}

    @app.get("/status")
    def status(_: None = Depends(_verify_key)):
        return {
            "model": _state["model"],
            "provider": _state["provider"],
            "auto": _state["auto"],
            "runtime_mode": "agno",
            "context_tokens": _state["applied_context"],
            "tools": router.available_tools(),
            "auth_enabled": bool(api_key),
        }

    @app.get("/metrics", include_in_schema=False)
    def metrics(_: None = Depends(_verify_key)):
        """Endpoint Prometheus — retorna métricas em text exposition format."""
        from fastapi.responses import PlainTextResponse
        text = _metrics.to_prometheus(
            model=_state["model"],
            provider=_provider_name,
            runtime=_runtime_metrics_snapshot(),
        )
        return PlainTextResponse(content=text, media_type="text/plain; version=0.0.4; charset=utf-8")

    @app.get("/tools")
    def tools_list(_: None = Depends(_verify_key)):
        return [router.tool_info(name) for name in router.available_tools()]

    @app.get("/models")
    def models_list(_: None = Depends(_verify_key)):
        try:
            installed = client.list_models()
        except Exception:
            installed = []
        return {
            "active": _state["model"],
            "installed": installed,
            "auto": _state["auto"],
            "auto_available": _auto_available,
            "tiers": {name: {"provider": p.provider, "model": p.model} for name, p in _router_profiles.items()},
        }

    @app.post("/models/switch")
    def models_switch(body: dict, _: None = Depends(_verify_key)):
        if body.get("auto") is True:
            if not _auto_available:
                raise HTTPException(status_code=409, detail=(
                    "Automático indisponível: ligue model.router_enabled e defina model.profiles no config."))
            _state["auto"] = True
            _save_selection()
            return {"active": _state["model"], "provider": _state["provider"],
                    "context_tokens": _state["applied_context"], "auto": True}
        new_model = (body.get("model") or "").strip()
        new_provider = (body.get("provider") or "").strip().lower()
        if not new_model:
            raise HTTPException(status_code=400, detail="Campo 'model' obrigatorio.")

        current_provider = _state["provider"]
        # Normaliza: se não veio provider, assume o atual
        if not new_provider:
            new_provider = current_provider

        # O provider atual já passou pela checagem do boot (e toda troca
        # posterior por esta guarda); só um provider DIFERENTE é reavaliado.
        if new_provider != current_provider and not _provider_allowed(new_provider):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"--local ativo: provider '{new_provider}' não roda nesta máquina; "
                    "troca recusada. Reinicie o serve sem --local para usar a nuvem."
                ),
            )

        if new_provider == current_provider:
            # Mesmo provider — valida com has_model() só para Ollama
            if current_provider in ("ollama", "") and not _state["client"].has_model(new_model):
                raise HTTPException(
                    status_code=404,
                    detail=f"Modelo '{new_model}' nao encontrado no {current_provider or 'provider atual'}.",
                )
            _state["model"] = new_model
        else:
            # Provider diferente — tenta reconstruir o client
            new_client = None
            if config_path is not None:
                try:
                    from .auxiliary_client import _build_client_for_provider
                    from .config_loader import load_config
                    cfg = load_config(config_path)
                    if model_selection.credential_missing(new_provider, cfg):
                        raise HTTPException(status_code=400, detail=(
                            f"Falta a chave ou o login de '{new_provider}'. "
                            "Configure em Configurações antes de usar este modelo."))
                    new_client = _build_client_for_provider(new_provider, new_model, cfg)
                except HTTPException:
                    raise
                except Exception as exc:
                    _log.warning(
                        "model switch failed for provider=%s model=%s: %s",
                        new_provider, new_model, exc,
                    )
                    raise HTTPException(
                        status_code=400,
                        detail=f"Nao foi possivel construir client para provider '{new_provider}'.",
                    ) from exc
            else:
                # Sem config_path — aceita a troca mas mantém o client atual
                # (o chat vai falhar se o provider for incompatível)
                pass

            _state["model"] = new_model
            _state["provider"] = new_provider
            if new_client is not None:
                _state["client"] = new_client

        # Contexto acompanha o modelo. Sem isto, trocar de um modelo local de
        # 8k para um cloud de 128k mantinha o budget em 8192 (6144 uteis) para
        # sempre — e o /status reportava o valor velho, escondendo o problema.
        _ctx_pedido = applied_context
        if config_path is not None:
            try:
                from .config_loader import load_config as _lc
                _ctx_pedido = int(_lc(config_path).model.requested_context)
            except Exception as exc:  # noqa: BLE001
                from .logging_config import log_suppressed
                log_suppressed("serve.switch.requested_context", exc)
        _state["applied_context"] = resolver_contexto_aplicado(
            _state["provider"], _ctx_pedido
        )
        _state["auto"] = False  # modelo escolhido à mão vale para todos os turnos
        _save_selection()

        # Warmup: sobe o modelo local na GPU já no switch (background), pra a
        # primeira mensagem não travar carregando vários GB. Só para Ollama.
        if _state["provider"] in ("ollama", ""):
            _oll_host = getattr(_state.get("client"), "host", None) or "http://localhost:11434"
            _warmup_ollama_model(_oll_host, _state["model"])

        return {
            "active": _state["model"],
            "provider": _state["provider"],
            "context_tokens": _state["applied_context"],
            "auto": False,
        }

    _register_observability_routes(
        app,
        _ObservabilityDeps(
            store=store,
            event_bus=event_bus,
            run_manager=run_manager,
            trace_store=trace_store,
            audit_log=audit_log,
            approval_manager=approval_manager,
            runtime_root=runtime_root,
        ),
        _verify_key,
    )

    from .server_chat import ChatRouteDependencies, build_chat

    chat_router, external_turn, resumed_turn = build_chat(ChatRouteDependencies(
        verify_key=_verify_key,
        metrics=_metrics,
        store=store,
        session_manager=session_manager,
        run_manager=run_manager,
        kernel=_kernel,
        router=router,
        state=_state,
        resolve_project_router=_resolve_project_router,
        resolve_request_context=_resolve_request_context,
        effective_workspace=_effective_ws,
        apply_request_context=_apply_request_context,
        new_context=_new_context,
        new_project_context=_new_context,
        resolve_turn_model=_resolve_turn_model,
        run_input=_run_input,
        publish_selected_skill=_publish_selected_skill,
        publish_route=_publish_route,
        turn_cost_recorder=_TurnCostRecorder,
        record_turn_budget=_record_turn_budget,
        format_response=_format_server_response,
        public_tool_log=_public_tool_log,
        run_agno_turn=_run_agno_turn,
        logger=_log,
        shell_approvals=shell_approvals,
    ))
    app.include_router(chat_router)

    from . import projects_registry
    from .core.runtime.resilience import RuntimeControl as _RuntimeControl
    from .scheduled_tasks import Backend as _ScheduleBackend, ScheduledTasks

    def _external_run_status(run_id: str) -> str | None:
        run = run_manager.get_run(run_id)
        return run.status if run is not None else None

    _runtime_control = _RuntimeControl(root=runtime_root)
    _scheduled["tasks"] = app.state.scheduled_tasks = ScheduledTasks(runtime_root, _ScheduleBackend(
        run_turn=external_turn,
        run_status=_external_run_status,
        projects=lambda: projects_registry.list_projects(enrich=False),
        kill_switch=_runtime_control.kill_switch_enabled,
    ))
    router._scheduled_tasks = app.state.scheduled_tasks

    from .card_detail import CardDetailer

    from .card_runner import Backend as _CardBackend, CardOutcome, CardRunner, CardTurn

    def _card_turn(turn: CardTurn) -> CardOutcome:
        """Um pedido ao agente feito pelo quadro: só leitura para detalhar, completo para executar."""
        from . import card_detail as cd, card_runner as cr
        from .agno_runtime import RunRequest
        from .config_loader import LoopSection, load_config
        from .core.context import ContextBuilder
        from .core.runtime.resilience import RunHeartbeat
        from .core.ux.progress import tool_phase
        from .cost_meter import cost_sink
        from .delta_stream import reset_sink, set_sink
        from .execution_control import ExecutionControl
        from .provider_retry import is_transient_failure
        from .tool_router import (card_approvals, reset_policy_approval_wait, reset_runtime_ids,
                                  set_policy_approval_wait, set_runtime_ids)

        agent_id = cd.AGENT_ID if turn.reading else cr.AGENT_ID
        active = _build_project_router(turn.workspace)
        if turn.reading:
            active = cd.restrict_to_reading(active)
            max_seconds, max_calls, max_cost = float(cd.TIMEOUT_S), cd.MAX_TOOL_CALLS, cr.MAX_COST_USD
        else:
            for name in [name for name in active._tools if name.startswith("kanban_")]:
                active._tools.pop(name)  # quem move o card é o Bauer, pelo resultado
            loop = load_config(config_path).loop if config_path is not None else LoopSection()
            max_seconds = 60.0 * min(cr.MAX_MINUTES, loop.max_minutes or cr.MAX_MINUTES)
            max_calls = min(cr.MAX_TOOL_CALLS, loop.max_tool_calls or cr.MAX_TOOL_CALLS)
            max_cost = min(cr.MAX_COST_USD, loop.max_cost_usd or cr.MAX_COST_USD)
        max_cost = min(max_cost, turn.max_usd)
        turn_client, turn_model, route = _resolve_turn_model(turn.prompt, None, agent_id)
        seen: dict[str, str] = {"run_id": "", "why": ""}

        class _Activity:
            def on_round(self) -> None:
                turn.on_activity("Pensando")

            def on_tool(self, name: str) -> None:
                turn.on_activity(tool_phase(name).label)

            def on_retry(self, attempt: int, delay_s: float) -> None:
                turn.on_activity(f"Modelo indisponível; tentativa {attempt} em {delay_s:.0f} s")

        def executor(payload: dict[str, Any]) -> dict[str, Any]:
            run_id = seen["run_id"] = payload["run_id"]
            if turn.reading:
                ctx, _ = (ContextBuilder(applied_context=int(_state["applied_context"]), provider=str(_state["provider"] or "ollama"))
                          .instrucao("seguranca", turn.instructions or cd.INSTRUCTIONS).montar())
            else:
                ctx = _new_context(active)
                ctx.add_ephemeral_system(cr.INSTRUCTIONS)
                if brief := _project_brief_block(turn.workspace):
                    ctx.add_ephemeral_system(brief)
            ctx.add_user(turn.prompt)
            if feedback := payload.get("replan_feedback"):
                ctx.add_ephemeral_system(f"Sua resposta anterior foi reprovada pela conferência: {feedback}. Corrija e conclua.")
            cost = _TurnCostRecorder(turn.session_id)
            clock = {"left": max_seconds - turn.used["seconds"], "at": time.monotonic()}

            def check() -> str | None:
                now = time.monotonic()
                elapsed, clock["at"] = now - clock["at"], now
                if turn.stop.is_set():
                    return "cancelled"
                if _runtime_control.kill_switch_enabled():
                    seen["why"] = "o bloqueio geral do Bauer está ligado"
                    return "kill_switch"
                run = run_manager.get_run(run_id)
                if run is not None and run.status == "waiting_approval":
                    turn.on_activity("Esperando a sua aprovação")
                    return None  # esperar a pessoa não gasta o tempo do card
                if run is not None and run.status in {"failed", "cancelled", "completed"}:
                    return "cancelled"
                clock["left"] -= elapsed
                if clock["left"] <= 0:
                    seen["why"] = f"{max_seconds / 60:.0f} minutos"
                elif turn.used["usd"] + cost.total_usd > max_cost:
                    seen["why"] = f"US$ {max_cost:.2f} de gasto"
                return "budget_exhausted" if seen["why"] else None

            control = ExecutionControl(run_id, turn.session_id, turn.workspace, check_callback=check)
            control.max_tool_calls = max(0, max_calls - turn.used["calls"])
            cost_token, ids_token = cost_sink.set(cost), set_runtime_ids(turn.session_id, run_id)
            wait_token, sink_token = set_policy_approval_wait(not turn.reading), set_sink(_Activity())
            # Marca que começou: sem isso a recuperação não fecha um card cortado à espera de aprovação.
            RunHeartbeat(store=event_bus.store).bater(run_id)
            turn.on_run(run_id)
            result: dict[str, Any] = {"status": "failed", "error": "", "tool_calls_count": 0}
            try:
                with control.activate(), card_approvals(cr.APPROVAL_WAIT_S, turn.grant):
                    text, log = _run_agno_turn(ctx, active, turn_client, turn_model, route,
                                               session_id=turn.session_id, run_id=run_id, agent_id=agent_id)
                result = {"status": "completed", "output": text, "tool_calls_count": len(log)}
            except Exception as exc:  # noqa: BLE001 - Kernel registra o resultado
                if not seen["why"] and control.check() == "budget_exhausted":
                    seen["why"] = f"{max_calls} ações"
                seen["transient"] = "1" if is_transient_failure(exc) else ""
                result = {"status": "failed", "error": str(exc), "tool_calls_count": len(getattr(exc, "partial_tool_log", []))}
            finally:
                control.close()
                reset_sink(sink_token)
                reset_policy_approval_wait(wait_token)
                cost_sink.reset(cost_token)
                reset_runtime_ids(ids_token)
                _record_turn_budget(cost, run_id, agent_id)
                turn.used.update(seconds=max_seconds - clock["left"], calls=turn.used["calls"] + control.tool_calls,
                                 usd=turn.used["usd"] + cost.total_usd)
            return {**result, "cost_estimate": round(cost.total_usd, 6), "llm_calls_count": cost.calls,
                    "usage_known": bool(cost.calls) and cost.usage_known}

        with store.turn(turn.session_id):
            out = _kernel.execute(
                RunRequest(task=turn.label, session_id=turn.session_id, agent_id=agent_id,
                           input={"message": turn.label, "endpoint": "/kanban"}, runtime_adapter="agno"),
                executor=executor)
        if out.status == "completed":
            return CardOutcome("completed", out.output or "")
        if out.status == "waiting_approval":  # a política pede aprovação antes de qualquer execução
            _kernel.cancel(out.run_id)
            return CardOutcome("blocked", f"A política do Bauer não deixa executar cards sozinho: {out.policy_reason}")
        if turn.stop.is_set():
            return CardOutcome("stopped")
        decided = [item for item in approval_manager.list() if item.run_id == out.run_id and item.status in {"expired", "denied"}]
        if decided:
            return CardOutcome("denied" if decided[-1].status == "denied" else "approval", decided[-1].reason)
        if seen["why"]:
            return CardOutcome("blocked" if "bloqueio" in seen["why"] else "limit", seen["why"])
        return CardOutcome("unavailable" if seen.get("transient") else "failed", out.error or f"execução {out.status}")

    def _read_only_turn(label: str, prompt: str, project_path: Path) -> str:
        out = _card_turn(CardTurn(label, prompt, project_path, f"card-{uuid.uuid4().hex}", reading=True))
        if out.status != "completed":
            raise RuntimeError(out.text or f"execução {out.status}")
        return out.text

    def _card_steps(session_id: str) -> str:
        from .turn_recovery import steps_text

        runs = [run for run in run_manager.list_runs() if run.session_id == session_id]
        last = max(runs, key=lambda run: run.started_at, default=None)
        return steps_text(event_bus.list_events(run_id=last.id)) if last else ""

    def _auto_mode() -> Any:
        from .card_auto import AutoMode
        from .paths import get_bauer_home

        return AutoMode(lambda: get_bauer_home() / "kanban_auto.json")

    card_runner = CardRunner(_CardBackend(
        run_turn=_card_turn, cancel_run=_kernel.cancel, previous_steps=_card_steps,
        paused=_runtime_control.kill_switch_enabled), _auto_mode()) if _kernel is not None else None
    app.state.card_runner = card_runner

    def _recover_cards() -> None:
        from . import projects_registry as pr

        if card_runner is not None:
            card_runner.recover([workspace, *(item["path"] for item in pr.list_projects())])

    app.state.recover_cards = _recover_cards

    def _recover_autopilot() -> None:
        from .autopilot_run import recover_runs

        recover_runs(runtime_root)

    app.state.recover_autopilot = _recover_autopilot

    from .turn_recovery import Backend as _RecoveryBackend, TurnRecovery

    def _expire_run_approvals(run_id: str) -> None:
        for record in approval_manager.list(status="pending"):
            if record.run_id == run_id and _kernel is not None:
                with contextlib.suppress(KeyError, ValueError):  # decidida neste instante
                    _kernel.expire_approval(record.id)

    app.state.turn_recovery = TurnRecovery(_RecoveryBackend(
        run_manager=run_manager, event_bus=event_bus, sessions=store,
        workspace_of=lambda sid, pid: _effective_ws(_resolve_chat_project(sid, pid)[0]),
        run_turn=resumed_turn,
        release_budget=budget_manager.release_run_reservation,
        expire_approvals=_expire_run_approvals,
        kill_switch=_runtime_control.kill_switch_enabled,
    ))

    from .mcp_server import KEY_ENV as _MCP_KEY_ENV

    app.state.mcp_app = None
    if mcp_key := os.environ.get(_MCP_KEY_ENV, "").strip():
        from .mcp_server import McpBackend, build_mcp_app
        from .workspace_manager_factory import get_workspace_manager

        app.state.mcp_app = build_mcp_app(McpBackend(
            run_turn=external_turn,
            run_status=_external_run_status,
            cancel_run=run_manager.cancel_run,
            projects=lambda: projects_registry.list_projects(enrich=False),
            tasks=lambda pid: get_workspace_manager(_resolve_project_router(None, pid)[0].workspace).list_tasks(),
        ), mcp_key)

    @app.post("/transcribe")
    async def transcribe(
        request: Request,
        file: UploadFile = File(...),
        _: None = Depends(_verify_key),
    ):
        """Transcreve áudio (gravado no microfone da UI) usando o mesmo pipeline
        STT do gateway (Groq/OpenAI Whisper ou faster-whisper local, conforme
        STT_PROVIDER) — ver bauer/transcription.py."""
        import tempfile

        import anyio

        from .transcription import AUDIO_EXTENSIONS, MAX_AUDIO_BYTES, transcribe_audio

        # (1) Rejeita cedo por Content-Length quando presente — evita começar a
        # materializar um upload gigante. NÃO é a única defesa (o header pode
        # mentir ou faltar); o corte por streaming abaixo é o que garante.
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail=(
                f"Áudio excede o limite de {MAX_AUDIO_BYTES // (1024 * 1024)}MB."
            ))

        # (2) Valida a extensão ANTES de escrever qualquer byte em disco.
        suffix = Path(file.filename or "audio.webm").suffix.lower() or ".webm"
        if suffix not in AUDIO_EXTENSIONS:
            raise HTTPException(status_code=415, detail=(
                f"Extensão {suffix!r} não suportada. Aceitas: "
                f"{', '.join(sorted(AUDIO_EXTENSIONS))}."
            ))

        # (3) Lê em streaming com corte rígido no limite — a defesa real contra
        # Content-Length ausente/mentiroso. Aborta e apaga assim que ultrapassa,
        # em vez de carregar o corpo inteiro em memória com `await file.read()`.
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp_path = Path(tmp.name)
                written = 0
                while True:
                    chunk = await file.read(1024 * 1024)  # 1MB por vez
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_AUDIO_BYTES:
                        raise HTTPException(status_code=413, detail=(
                            f"Áudio excede o limite de {MAX_AUDIO_BYTES // (1024 * 1024)}MB."
                        ))
                    tmp.write(chunk)

            # transcribe_audio é síncrono e pode levar segundos (Whisper local
            # ou HTTP p/ Groq/OpenAI). Numa rota async, rodá-lo inline travaria
            # o event loop — joga p/ o threadpool. (Plano 023 #20.)
            result = await anyio.to_thread.run_sync(transcribe_audio, tmp_path)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

        if not result["success"] and result.get("no_speech"):
            return {
                "transcript": "",
                "provider": str(result.get("provider") or ""),
            }
        if not result["success"]:
            raise HTTPException(status_code=422, detail=result["error"])
        return {"transcript": result["transcript"], "provider": result["provider"]}

    @app.post("/speak")
    async def speak(
        body: SpeechRequest,
        _: None = Depends(_verify_key),
    ):
        """Sintetiza uma resposta do chat para reprodução no navegador.

        O texto continua sendo entregue pelo SSE mesmo que o TTS esteja
        indisponível. A síntese roda no threadpool porque Kokoro e os demais
        providers são síncronos e não podem bloquear o event loop.
        """
        import anyio
        import tempfile

        from starlette.background import BackgroundTask

        from .tts import synthesize_speech

        fd, raw_path = tempfile.mkstemp(prefix="bauer-web-tts-", suffix=".wav")
        os.close(fd)
        temp_path = Path(raw_path)

        try:
            result = await anyio.to_thread.run_sync(
                synthesize_speech,
                body.text,
                temp_path,
            )
        except Exception as exc:  # noqa: BLE001 — voz é saída acessória
            _log.warning("text-to-speech failed: %s", exc)
            temp_path.unlink(missing_ok=True)
            raise HTTPException(status_code=503, detail="Síntese de voz indisponível.") from exc

        if not result.get("success"):
            _log.warning("text-to-speech unavailable: %s", result.get("error"))
            temp_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=503,
                detail=result.get("error") or "Síntese de voz indisponível.",
            )

        audio_path = Path(str(result.get("path") or temp_path))
        if not audio_path.is_file() or audio_path.stat().st_size == 0:
            temp_path.unlink(missing_ok=True)
            raise HTTPException(status_code=503, detail="Síntese de voz retornou áudio vazio.")

        def cleanup() -> None:
            audio_path.unlink(missing_ok=True)
            if audio_path != temp_path:
                temp_path.unlink(missing_ok=True)

        return FileResponse(
            audio_path,
            media_type="audio/wav",
            filename="bauer-response.wav",
            background=BackgroundTask(cleanup),
        )

    @app.get("/chat/context")
    def chat_context(
        session_id: Optional[str] = Query(None),
        project_id: Optional[str] = Query(None),
        _: None = Depends(_verify_key),
    ):
        """Projeto/workspace efetivos, sem iniciar uma conversa ou execução."""
        _, context = _resolve_chat_project(_session_id_param(session_id), project_id)
        return context

    @app.get("/stream")
    def stream(
        message: str = Query(..., description="Mensagem do usuario"),
        session_id: Optional[str] = Query(None, description="ID de sessao existente"),
        project_id: Optional[str] = Query(None, description="Projeto explicito (sobrepoe sessao/ativo global)"),
        _: None = Depends(_verify_key),
    ):
        """Resposta em tempo real via Server-Sent Events (SSE)."""
        _metrics.stream_requests_total += 1
        session_id = _session_id_param(session_id)
        sid = session_id or store.new_id()

        # A typed confirmation is a decision only when it is unambiguous and
        # scoped to this exact browser session. Previously "confirmo" became a
        # new LLM turn, while the original approval stayed pending and the
        # model kept requesting the same card. Multiple pending cards remain
        # button-only to avoid choosing the wrong command.
        if session_id and _kernel is not None and _is_text_approval_confirmation(message):
            pending = [
                record for record in approval_manager.list(status="pending")
                if record.session_id == sid and record.run_id
            ]
            if len(pending) == 1:
                record = pending[0]
                try:
                    scope = "run" if (
                        record.operation == "shell.execute"
                        and record.tool_name == "run_command"
                    ) else "once"
                    _kernel.approve(record.id, scope=scope)
                except (KeyError, ValueError) as exc:
                    _log.info("typed approval was not applicable: %s", type(exc).__name__)
                else:
                    def _typed_approval_ack():
                        yield _sse(
                            "Aprovação registrada para a solicitação pendente desta sessão. "
                            "A execução continuará no stream original.",
                        )
                        yield _sse(sid, event="done")

                    return StreamingResponse(
                        _typed_approval_ack(), media_type="text/event-stream",
                        headers={"X-Session-ID": sid, "X-Bauer-Run-ID": record.run_id},
                    )
        active_router, project_context = _resolve_chat_project(sid, project_id)
        active_project_id = project_context["project"]["id"] if project_context["project"] else None
        resolved = _resolve_request_context(message, _effective_ws(active_router))
        resolved["project_id"] = active_project_id
        request_agent_id = resolved.get("agent_id") or "serve.stream"
        session_state = {"transport": "sse", "endpoint": "/stream"}
        if active_project_id:
            session_state["project_id"] = active_project_id  # sticky: fixa nesta sessão
        session_manager.get_or_create_session(
            sid,
            agent_id=request_agent_id,
            state=session_state,
        )

        waiting_for_approval = False
        approval_id: str | None = None
        if _kernel is not None:
            # ── Kernel 6c: ADMISSÃO pelo kernel, execução com o motor de sempre.
            # O /stream mantém uma thread órfã com persistência própria após
            # timeout/desconexão — envolvê-lo em kernel.stream() disputaria a
            # posse do run com essa thread. kernel.admit() dá a governança
            # (estados created→planning→policy_check→queued, kill-switch,
            # policy/budget ANTES de qualquer LLM) e devolve a execução ao
            # motor comprovado abaixo, que completa/falha o run como sempre.
            from .agno_runtime import RunRequest as _KReq
            run, _early = _kernel.admit(_KReq(
                task=message, session_id=sid, agent_id=request_agent_id,
                input=_run_input(message, "/stream", resolved),
                runtime_adapter="agno",
            ))
            if _early is not None:
                # Uma aprovação não é um fim de stream. Mantemos o contexto do
                # turno e aguardamos a decisão mais abaixo, para que a mesma
                # conexão possa continuar assim que a aba Approvals aprovar.
                if _early.status == "waiting_approval" and _early.approval_id:
                    waiting_for_approval = True
                    approval_id = _early.approval_id
                else:
                    _blocked_msg = f"⛔ {_early.error or _early.policy_reason or 'bloqueado pela política'}"

                    def _blocked_stream(msg=_blocked_msg):
                        import json
                        yield _sse(json.dumps(project_context, ensure_ascii=False), event="context")
                        yield _sse(json.dumps({"kind": "chat.activity", "payload": _chat_activity_snapshot(sid, _early.run_id)}, ensure_ascii=False), event="internal")
                        yield _sse(msg)
                        yield _sse(sid, event="done")

                    return StreamingResponse(
                        _blocked_stream(), media_type="text/event-stream",
                        headers={"X-Session-ID": sid, "X-Bauer-Run-ID": _early.run_id},
                    )
            if not waiting_for_approval:
                run_manager.start_run(run.id)  # queued → running; worker completa/falha
        else:
            # caminho legado (kernel.enabled=false — default, intocado)
            run = run_manager.create_run(
                session_id=sid,
                agent_id=request_agent_id,
                runtime_adapter="agno",
                input=_run_input(message, "/stream", resolved),
                status="running",
            )

        ctx = _new_context(active_router)
        _publish_selected_skill(run.id, sid, request_agent_id, resolved)

        # Roteamento por-turno resolvido AQUI (fora da thread): o par
        # (client, model) é capturado pelo worker; a decisão vira evento SSE
        # `route` no gerador + evento de runtime na Observabilidade.
        _turn_client, _turn_model, _route = _resolve_turn_model(message, sid, request_agent_id)
        _publish_route(run.id, sid, request_agent_id, _route)

        # A desconexão de uma UI enquanto a aprovação ainda está pendente não
        # deve cancelar a run: o operador pode aprovar pela aba Approvals.
        execution_state = {"started": False}

        def _event_stream():
            # O turno roda no MESMO motor do CLI e do POST /chat —
            # run_agno_round: native function calling quando o
            # provider suporta, batch de tool calls, guardrails, dedup, timeout
            # de tool, recovery de resposta vazia, detecção de loop e fallback
            # de provider. Antes o /stream reimplementava um mini-loop próprio
            # (só tool-bridge, 1 tool por rodada, sem nada disso), e o
            # comportamento do agente divergia visivelmente do `bauer agent`.
            #
            # Padrão do gateway (channel_base._execute_turn): o turno roda numa
            # thread daemon com um delta-sink instalado (ContextVar não cruza
            # threads); os eventos chegam por uma fila e viram frames SSE aqui.
            import json as _json
            import queue as _queue
            import threading as _threading

            from .agent_response import texto_de_pseudo_json

            yield _sse(_json.dumps(project_context, ensure_ascii=False), event="context")
            yield _sse(_json.dumps({"kind": "chat.activity", "payload": _chat_activity_snapshot(sid, run.id)}, ensure_ascii=False), event="internal")

            events: "_queue.Queue[tuple[str, str]]" = _queue.Queue()
            result: dict = {}

            class _QueueSink:
                def on_delta(self, chunk: str) -> None:
                    events.put(("delta", chunk))

                def on_round(self) -> None:
                    events.put(("round", ""))

                def on_tool(self, name: str) -> None:
                    events.put(("tool", name))

            def _safe_event_value(value: Any, *, limit: int = 120) -> str:
                text = str(value or "")
                text = " ".join(text.split())
                return text[:limit]

            def _on_agno_event(event: dict[str, Any]) -> None:
                """Projeta eventos Agno para runtime + SSE sem payload sensível."""
                event_type = _safe_event_value(event.get("event"), limit=64)
                if event_type == "message.delta":
                    # O AgnoRuntimeAdapter também encaminha o mesmo chunk pelo
                    # delta_stream instalado nesta thread. O sink é a única
                    # fonte de texto SSE; manter os eventos aqui duplicaria
                    # cada trecho no cliente.
                    return

                data = event.get("data") if isinstance(event.get("data"), dict) else {}
                agent_id = _safe_event_value(event.get("agent_id"), limit=96)
                agent_name = _safe_event_value(data.get("agent_name"), limit=96)
                team_id = _safe_event_value(data.get("team_id"), limit=96)
                status = _safe_event_value(event.get("status"), limit=32)

                publishable = {
                    "agent.started", "agent.message.sent", "agent.completed",
                    "agent.cancelled", "agent.failed", "task.delegated",
                }
                if event_type not in publishable:
                    return

                # Ferramentas chegam pelo sink de texto, como no motor nativo.
                if event_type.startswith("agent.") or event_type == "task.delegated":
                    events.put(("agent", _json.dumps({
                        "internal": True,
                        "event": event_type,
                        "status": status,
                        "agent_id": agent_id,
                        "agent_name": agent_name,
                        "team_id": team_id,
                    }, ensure_ascii=False)))

            _cost = _TurnCostRecorder(sid)

            @store.serialized(sid)
            def _worker() -> None:
                from .cost_meter import cost_sink
                from .delta_stream import reset_sink, set_sink
                from .tool_router import reset_runtime_ids, set_runtime_ids, set_policy_approval_wait, reset_policy_approval_wait
                current = run_manager.get_run(run.id)
                from .core.runtime.resilience import RunHeartbeat
                from .core.runtime.run_manager import TERMINAL_RUN_STATUSES
                if current is not None and current.status in TERMINAL_RUN_STATUSES:
                    budget_manager.release_run_reservation(run.id)
                    events.put(("end", ""))
                    return
                ctx.messages = store.load(sid)
                _apply_request_context(ctx, resolved)
                ctx.add_user(message)
                # O primeiro pulso marca que o turno começou; ver turn_recovery.
                pulse = RunHeartbeat(store=event_bus.store)
                pulse.bater(run.id)
                beating = pulse.pulso(run.id)
                beating.__enter__()
                token = set_sink(_QueueSink())
                cost_token = cost_sink.set(_cost)
                # ContextVar (não atributo de instância): active_router pode ser
                # o router de projeto, reusado por outra sessão/turno concorrente
                # no MESMO projeto — instalar aqui (nesta thread) evita a corrida
                # de duas threads pisando no session/run id uma da outra.
                wait_token = set_policy_approval_wait(True)
                ids_token = set_runtime_ids(sid, run.id)
                try:
                    effective_message = shell_approvals.resolve(sid, message, active_router)
                    if effective_message != message:
                        ctx.add_ephemeral_system(effective_message)
                    with shell_approvals.capture(sid, _effective_ws(active_router), effective_message):
                        resp, tool_log = _run_agno_turn(
                            ctx, active_router, _turn_client, _turn_model, _route,
                            session_id=sid, run_id=run.id, agent_id=request_agent_id,
                            on_event=_on_agno_event,
                            on_model=lambda data: events.put(("route", {**data, "tier": "reserva"})),
                        )
                    result["response"] = shell_approvals.prompt(sid, _effective_ws(active_router), presented=False) or resp
                    result["tool_log"] = tool_log
                except BaseException as exc:  # noqa: BLE001 — repassa ao gerador
                    result["error"] = exc
                    result["tool_log"] = getattr(exc, "partial_tool_log", [])
                    _log.error(
                        "Falha no turno /stream (run %s): %s: %s",
                        run.id, type(exc).__name__, redact_text(str(exc)),
                    )
                finally:
                    beating.__exit__(None, None, None)
                    cost_sink.reset(cost_token)
                    reset_sink(token)
                    reset_runtime_ids(ids_token)
                    reset_policy_approval_wait(wait_token)
                    # Persistência ÚNICA aqui (não no gerador): se o turno estourar
                    # o _STREAM_TURN_TIMEOUT_SECONDS, o gerador já retornou e a SSE
                    # já fechou, mas esta thread (órfã) continua rodando até o fim
                    # do turno — write_file/run_command executam de verdade. Sem
                    # isso, o `store.save` do timeout salvava um ctx.messages
                    # META-DO-CAMINHO (perdendo os tool calls que rodaram DEPOIS do
                    # corte), e a run ficava marcada "failed" mesmo quando o
                    # trabalho terminou com sucesso — daí o usuário via "cancelei"
                    # mas o arquivo já tinha sido criado (só a 2ª mensagem via o
                    # resultado). Persistir aqui, sempre, faz a sessão e a run
                    # convergirem para o estado real assim que o turno de fato
                    # acaba — mesmo com o cliente HTTP já desconectado.
                    try:
                        current = run_manager.get_run(run.id)
                        terminal_status = current is not None and (
                            current.status in {"completed", "cancelled"}
                            or (
                                current.status == "failed"
                                and current.error != "stream turn timeout"
                            )
                        )
                        _tlog = result.get("tool_log") or []
                        _metrics.tool_calls_total += len(_tlog)
                        _record_turn_budget(_cost, run.id, request_agent_id)
                        run_manager.update_run(
                            run.id, cost_estimate=round(_cost.total_usd, 6),
                            tool_calls_count=len(_tlog), llm_calls_count=_cost.calls, usage_known=bool(_cost.calls) and _cost.usage_known,
                        )
                        try:
                            store.save(sid, ctx.messages, workspace=_effective_ws(active_router))
                            session_manager.touch_session(sid, state={"last_run_id": run.id})
                            formatted = _format_server_response(str(result.get("response", "")))
                        except Exception as exc:  # noqa: BLE001 - settle completed work on save failure
                            result.setdefault("error", exc)
                            _log.exception("Falha ao salvar sessão /stream (run %s)", run.id)
                        if not terminal_status:
                            if "error" in result:
                                run_manager.fail_run(run.id, str(result["error"]))
                            else:
                                run_manager.complete_run(
                                    run.id,
                                    output={"response": formatted},
                                    tool_calls_count=len(_tlog),
                                    cost_estimate=round(_cost.total_usd, 6),
                                )
                    except Exception:  # noqa: BLE001 — persistência nunca derruba a thread
                        _log.exception("Falha ao persistir turno /stream (run %s)", run.id)
                    events.put(("end", ""))

            # Sinaliza a skill auto-selecionada para a UI (paridade com a linha
            # "↳ skill 'X' (NN%)" que o CLI imprime). O conteúdo da skill já foi
            # injetado no contexto por _apply_request_context; aqui é só o aviso
            # visível de que ela disparou.
            _selected_skill = resolved.get("skill")
            if _selected_skill is not None:
                yield _sse(
                    _json.dumps({
                        "internal": True,
                        "name": getattr(_selected_skill, "name", ""),
                        "score": getattr(_selected_skill, "score", None),
                    }, ensure_ascii=False),
                    event="skill",
                )

            # Modelo roteado deste turno (S34c) — indicador na UI.
            if _route is not None:
                yield _sse(
                    _json.dumps({
                        "internal": True,
                        "tier": _route.profile,
                        "provider": _route.provider,
                        "model": _route.model,
                        "task_type": _route.task_type,
                    }, ensure_ascii=False),
                    event="route",
                )

            worker_start_lock = _threading.Lock()

            def _start_worker() -> None:
                with worker_start_lock:
                    if execution_state["started"]:
                        return
                    current = run_manager.get_run(run.id)
                    if current is None or current.status not in {"queued", "running"}:
                        return
                    if current.status == "queued":
                        run_manager.start_run(run.id)
                    execution_state["started"] = True
                    worker = _threading.Thread(
                        target=_worker, name=f"bauer-stream:{sid[:8]}", daemon=True,
                    )
                    worker.start()

            if waiting_for_approval:
                def _await_initial_approval() -> None:
                    """The admission wait survives navigation to Approvals."""
                    wait_deadline = time.monotonic() + max(
                        1.0, float(os.environ.get("BAUER_APPROVAL_WAIT_SECONDS", "3600")),
                    )
                    try:
                        while time.monotonic() < wait_deadline:
                            current = run_manager.get_run(run.id)
                            if current is None or current.status in {"failed", "cancelled", "completed"}:
                                return
                            decision = approval_manager.get(approval_id or "")
                            if decision is not None and decision.status == "approved" and current.status in {"queued", "running"}:
                                _start_worker()
                                return
                            time.sleep(0.1)
                        _kernel.expire_approval(approval_id or "")
                    except Exception as exc:  # noqa: BLE001 — preserve terminal decisions
                        _kernel._fail_se_nao_terminal(
                            run.id, f"falha na espera de aprovação: {type(exc).__name__}", [],
                        )

                _threading.Thread(
                    target=_await_initial_approval,
                    name=f"bauer-approval:{sid[:8]}", daemon=True,
                ).start()
                # Não expõe payload/argumentos da solicitação. O cartão usa a
                # mesma informação pública da aba Approvals.
                record = approval_manager.get(approval_id or "")
                from .approval_presentation import approval_summary

                public_approval = {
                    "id": approval_id,
                    "run_id": run.id,
                    "session_id": sid,
                    "operation": getattr(record, "operation", "runtime.execute"),
                    "tool_name": getattr(record, "tool_name", ""),
                    "reason": redact_text(getattr(record, "reason", "A execução requer aprovação humana.")),
                    "risk_level": getattr(record, "risk_level", "unknown"),
                    "status": "pending",
                    "scope": getattr(record, "scope", "once"),
                    "summary": approval_summary(record),
                }
                yield _sse(_json.dumps(public_approval, ensure_ascii=False), event="approval")

                while True:
                    if execution_state["started"]:
                        yield _sse(_json.dumps({"id": approval_id, "status": "approved"}), event="approval")
                        break
                    current = run_manager.get_run(run.id)
                    if current is None or current.status in {"failed", "cancelled", "completed"}:
                        record = approval_manager.get(approval_id or "")
                        if record is not None:
                            yield _sse(_json.dumps({
                                "id": record.id, "status": record.status,
                                "scope": getattr(record, "scope", "once"),
                            }), event="approval")
                        yield _sse("A execução foi encerrada; a aprovação não iniciará comandos.")
                        yield _sse(sid, event="done")
                        return
                    record = approval_manager.get(approval_id or "")
                    if record is None:
                        run_manager.fail_run_se_nao_terminal(
                            run.id, "solicitação de aprovação não encontrada"
                        )
                        yield _sse("A solicitação de aprovação não está mais disponível.")
                        yield _sse(sid, event="done")
                        return
                    status = getattr(record, "status", "")
                    if status == "approved":
                        current = run_manager.get_run(run.id)
                        if current is not None and current.status == "waiting_approval":
                            # The decision endpoint owns the resume transition.
                            # Do not race it after observing a persisted decision.
                            yield _sse("", event="keepalive")
                            time.sleep(0.1)
                            continue
                        # The independent waiter starts the worker, including
                        # when the browser has already left the Chat.
                        yield _sse("", event="keepalive")
                        time.sleep(0.1)
                        continue
                    if status == "denied":
                        yield _sse(_json.dumps({"id": approval_id, "status": "denied"}), event="approval")
                        yield _sse("A aprovação foi negada; a execução não foi iniciada.")
                        yield _sse(sid, event="done")
                        return
                    # Mantém a conexão viva sem transformar heartbeat em texto
                    # do Chat. A decisão continua sendo lida do store.
                    yield _sse("", event="keepalive")
                    time.sleep(0.5)
            else:
                _start_worker()

            available = set(active_router.available_tools())
            gate = _StreamGate()  # retém possíveis tool-call JSON (ver docstring)
            emitted_any = False   # já mandamos texto ao cliente (p/ separador)
            turn_sep = False      # próximo texto abre um bloco novo (pós-tool)
            round_raw: list[str] = []  # deltas crus da rodada corrente do LLM
            deadline = time.monotonic() + _STREAM_TURN_TIMEOUT_SECONDS

            def _flush_gate() -> str:
                leftover = _strip_action_block(gate.flush(), available).strip("\n")
                return leftover

            def _emit_text(text: str, *, event: str | None = None):
                nonlocal emitted_any, turn_sep
                if not text.strip():
                    return None
                text = redact_text(text)
                if turn_sep:
                    text = "\n\n" + text.lstrip("\n")
                    turn_sep = False
                emitted_any = True
                prompt = shell_approvals.prompt(sid, _effective_ws(active_router), presented=False)
                if prompt and prompt in text:
                    shell_approvals.prompt(sid, _effective_ws(active_router))
                return _sse(text, event=event)

            ended = False
            emitted_approval_status: dict[str, str] = {}
            last_approval_clock = time.monotonic()

            def _approval_frames():
                """Emite cada approval do turno uma vez, inclusive se já resolveu."""
                from .approval_presentation import approval_summary

                for record in approval_manager.list():
                    if record.run_id != run.id:
                        continue
                    if record.status not in {"pending", "approved", "denied", "expired", "cancelled"}:
                        continue
                    if emitted_approval_status.get(record.id) == record.status:
                        continue
                    emitted_approval_status[record.id] = record.status
                    yield _sse(_json.dumps({
                        "id": record.id,
                        "run_id": run.id,
                        "session_id": sid,
                        "operation": record.operation,
                        "tool_name": record.tool_name,
                        "reason": redact_text(record.reason),
                        "risk_level": record.risk_level,
                        "status": record.status,
                        "scope": getattr(record, "scope", "once"),
                        "summary": approval_summary(record),
                    }, ensure_ascii=False), event="approval")

            while not ended:
                now = time.monotonic()
                waiting_run = run_manager.get_run(run.id)
                if waiting_run is not None and waiting_run.status == "waiting_approval":
                    # Human response time is not tool/LLM execution time.
                    deadline += now - last_approval_clock
                last_approval_clock = now
                for frame in _approval_frames():
                    yield frame
                try:
                    kind, payload = events.get(timeout=0.25)
                except _queue.Empty:
                    # Sem eventos: checa cancelamento e timeout de turno. Em
                    # ambos os casos a thread órfã continua até o fim do turno
                    # (mesma limitação do gateway) — só paramos de streamar.
                    current_run = run_manager.get_run(run.id)
                    if current_run is not None and current_run.status == "cancelled":
                        yield _sse(sid, event="done")
                        return
                    # Tool calls em modo enforce ficam bloqueadas dentro da
                    # thread do turno. Publicamos a solicitação aqui, sem
                    # payload/argumentos, para o cartão aparecer no Chat em
                    # paralelo à aba Approvals.
                    for frame in _approval_frames():
                        yield frame
                    if time.monotonic() > deadline:
                        yield _sse(
                            "⏱ Essa tarefa passou de "
                            f"{_STREAM_TURN_TIMEOUT_SECONDS}s e a conexão foi "
                            "encerrada, mas o trabalho pode ter continuado (e "
                            "concluído) em segundo plano — ações como criar/editar "
                            "arquivos já executadas não são desfeitas. Confira o "
                            "resultado antes de repetir o pedido, ou dê uma olhada "
                            "no workspace/Kanban."
                        )
                        # Only the worker owns persistence and the run's
                        # result. A connection timeout does not stop its work.
                        yield _sse(sid, event="done")
                        return
                    continue

                if kind == "delta":
                    round_raw.append(payload)
                    frame = _emit_text(gate.feed(payload))
                    if frame:
                        yield frame
                elif kind == "round":
                    # Nova chamada ao LLM: o que sobrou da rodada anterior é
                    # narração misturada com JSON de actions — manda a narração.
                    frame = _emit_text(_flush_gate())
                    if frame:
                        yield frame
                    round_raw = []
                    turn_sep = emitted_any
                elif kind == "tool":
                    # A rodada pode ter começado com uma narração falsa (ou
                    # um JSON parcial). Só o resultado pós-tool deve chegar à
                    # UI; descarta tudo que veio antes da chamada. O evento
                    # em si permanece interno: o chat público nunca recebe
                    # nomes, argumentos ou progresso de ferramentas.
                    gate.discard()
                    # Even when retained for internal diagnostics, the frame
                    # is explicitly non-public and the frontend ignores it.
                    try:
                        from .core.ux import tool_phase
                        _ph = tool_phase(payload)
                        _tool_data = _json.dumps(
                            {"internal": True, "name": payload,
                             "label": _ph.label, "icon": _ph.icon},
                            ensure_ascii=False,
                        )
                    except Exception:  # noqa: BLE001
                        _tool_data = _json.dumps({"internal": True})
                    yield _sse(_tool_data, event="tool")
                elif kind == "route":
                    yield _sse(_json.dumps({"internal": True, **payload}, ensure_ascii=False), event="route")
                elif kind == "agent":
                    # O payload já foi projetado por allowlist em
                    # `_on_agno_event`; o frontend ainda aplica sua própria
                    # sanitização antes de renderizar.
                    yield _sse(payload, event="agent")
                else:  # "end"
                    ended = True

                if time.monotonic() > deadline and not ended:
                    yield _sse(
                        "⏱ Essa tarefa passou de "
                        f"{_STREAM_TURN_TIMEOUT_SECONDS}s e a conexão foi "
                        "encerrada, mas o trabalho pode ter continuado (e "
                        "concluído) em segundo plano — ações como criar/editar "
                        "arquivos já executadas não são desfeitas. Confira o "
                        "resultado antes de repetir o pedido, ou dê uma olhada "
                        "no workspace/Kanban."
                    )
                    # The worker persists the complete turn under its session
                    # lock, even after this connection stops observing it.
                    yield _sse(sid, event="done")
                    return

            # A fast tool may finish before the poll observes its decision.
            for frame in _approval_frames():
                yield frame

            # Persistência (sessão + status/custo da run) já foi feita no
            # `finally` do _worker acima — é a ÚNICA fonte de verdade, inclusive
            # quando o timeout dispara e este trecho abaixo nunca roda (a thread
            # segue sozinha até o fim e persiste por conta própria). Aqui só
            # resta emitir o texto final ao cliente ainda conectado.
            if "error" in result:
                yield _sse(
                    "[Erro: resposta indisponível — " + model_selection.failure_reason(
                        result["error"], (_route.provider if _route else "") or _state["provider"], _turn_model,
                    ) + "]",
                )
                yield _sse(sid, event="done")
                return

            raw_response = str(result.get("response", ""))

            # Cauda: o que ficou retido na gate + resposta que não passou pelo
            # stream (native tool calling não emite deltas de texto; sínteses
            # como "[Loop detectado]" e recovery também chegam só no retorno).
            tail = _flush_gate()
            if raw_response.strip() and raw_response.strip() != "".join(round_raw).strip():
                final_text = texto_de_pseudo_json(raw_response) or raw_response
                final_text = _strip_action_block(final_text, available).strip("\n")
                tail = f"{tail}\n\n{final_text}" if tail.strip() else final_text
            elif not emitted_any and not tail.strip():
                # Rodada única toda retida na gate (ex.: pseudo-JSON de conversa
                # de modelos pequenos) — extrai o texto e manda.
                clean = texto_de_pseudo_json(raw_response)
                if clean:
                    tail = clean
            frame = _emit_text(tail)
            if frame:
                yield frame

            yield _sse(sid, event="done")

        def _event_stream_cancelavel():
            """Desconexão do cliente CANCELA o run.

            Quando o browser fecha a aba (ou o curl é interrompido), o Starlette
            para de iterar e FECHA este gerador — o que levanta GeneratorExit
            aqui dentro. Antes ninguém escutava isso: o turno seguia até o fim,
            gerando na GPU para um cliente que não existe mais. Medido no
            Beelink: um /stream abandonado continuou pedindo tools e rodando
            `execute_code` por segundos depois do cliente sumir.

            O laço do `_event_stream` já sabia parar quando o run vira
            "cancelled" (era o caminho do POST /runs/{id}/cancel); só faltava
            alguém marcar isso na desconexão.
            """
            interno = _event_stream()
            try:
                yield from interno
            except GeneratorExit:
                # A aprovação é uma espera deliberada. Se o usuário mudou de
                # aba antes de decidir, preserve a run para a fila Approvals.
                current = run_manager.get_run(run.id)
                # Keep any run that has entered the approval protocol alive.
                # A tool approval can be created a few milliseconds after the
                # admission approval resumes; checking only ``pending`` here
                # races that transition and cancels the run before the next
                # card is persisted.  The approval ledger is the durable
                # marker that this run belongs to a human-mediated workflow.
                has_approval_protocol = any(
                    record.run_id == run.id
                    for record in approval_manager.list()
                )
                if (
                    execution_state["started"]
                    and current is not None
                    and current.status not in {"waiting_approval", "queued"}
                    and not has_approval_protocol
                ):
                    try:
                        run_manager.cancel_run(run.id)
                    except Exception as exc:  # noqa: BLE001 — teardown nunca propaga
                        from .logging_config import log_suppressed
                        log_suppressed("server.stream_disconnect_cancel", exc)
                interno.close()
                raise

        return StreamingResponse(
            _event_stream_cancelavel(),
            media_type="text/event-stream",
            headers={"X-Session-ID": sid, "X-Bauer-Run-ID": run.id},
        )

    # ── Modo autônomo (/loop da UI web) ───────────────────────────────────────
    #
    # O /loop da CLI disponível via HTTP: POST /loop dispara um laço de rodadas
    # em background (mesma semântica de conclusão da CLI — ver bauer/serve_loop),
    # governado: admissão pelo Kernel quando kernel.enabled, kill-switch e
    # cancelamento checados ENTRE rodadas, orçamento de segurança do config
    # (loop.max_minutes/max_tool_calls/max_cost_usd — request só REDUZ, nunca
    # aumenta). A UI acompanha por GET /loop/{run_id} e para com POST .../stop.
    from .core.runtime.resilience import RuntimeControl as _LoopControl
    _loop_control = _LoopControl(store=event_bus.store)

    class LoopStartRequest(PydanticModel):
        message: str
        session_id: Optional[str] = None
        project_id: Optional[str] = None
        max_minutes: Optional[int] = None
        max_tool_calls: Optional[int] = None
        max_cost_usd: Optional[float] = None

        _check_session_id = field_validator("session_id")(optional_session_id)

    def _loop_limits(req: LoopStartRequest) -> dict:
        """Limites efetivos via helper único (serve_loop.resolve_loop_limits):
        config é o TETO, o request só aperta (clamp_to_config=True)."""
        from .config_loader import LoopSection
        from .serve_loop import resolve_loop_limits
        loop_section = LoopSection()
        try:
            if config_path is not None:
                from .config_loader import load_config as _load_loop_cfg
                loop_section = _load_loop_cfg(config_path).loop
        except Exception as exc:  # noqa: BLE001 — defaults do LoopSection seguram
            _log.debug("loop config load failed: %s", exc)
        overrides = {"max_minutes": req.max_minutes, "max_tool_calls": req.max_tool_calls,
                     "max_cost_usd": req.max_cost_usd}
        try:
            limits = resolve_loop_limits(loop_section, overrides, clamp_to_config=True)
        except ValueError as exc:
            # Limites inválidos vindos do request (max_minutes<=0, custo negativo…)
            # são erro do cliente — 422, não 500 com stacktrace.
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # JSON histórico do endpoint: as chaves numéricas (sem approval).
        # None = sem limite (sprint 79).
        return {"max_minutes": limits.max_minutes, "max_tool_calls": limits.max_tool_calls,
                "max_cost_usd": limits.max_cost_usd, "max_rounds": limits.max_rounds}

    def _start_loop_impl(req: LoopStartRequest, _workspace_override: Path | None = None):
        import threading as _threading

        from .config_loader import load_config
        from .core.runtime.agno_turn import loop_control, run_agno_round
        from .serve_loop import LoopState, loop_registry, run_loop_rounds

        if config_path is None:
            raise HTTPException(status_code=503, detail="/loop requer um config.yaml no Bauer Server.")
        loop_cfg = load_config(config_path)
        if _state["client"] is client and not _provider_allowed(str(loop_cfg.model.provider)):
            # O laço lê o provider do config: sob --local ele não pode sair da máquina.
            raise HTTPException(status_code=503, detail="--local: o provider do config.yaml não é desta máquina.")
        sid = req.session_id or store.new_id()
        if _workspace_override is not None:
            active_router = _build_project_router(_workspace_override)
            active_project_id = req.project_id
        else:
            active_router, active_project_id = _resolve_project_router(sid, req.project_id)
        resolved = _resolve_request_context(req.message, _effective_ws(active_router))
        resolved["project_id"] = active_project_id
        request_agent_id = "serve.loop"
        session_state = {"transport": "http", "endpoint": "/loop"}
        if active_project_id:
            session_state["project_id"] = active_project_id
        session_manager.get_or_create_session(sid, agent_id=request_agent_id,
                                              state=session_state)

        limits = _loop_limits(req)
        run_input = {**_run_input(req.message, "/loop", resolved), "limits": limits}

        if _kernel is not None:
            from .agno_runtime import RunRequest as _KReq
            run, _early = _kernel.admit(_KReq(
                task=req.message, session_id=sid, agent_id=request_agent_id,
                input=run_input,
                # /loop da web: o usuário dispara e sai. Ver
                # RunRequest.autonomous.
                autonomous=True, runtime_adapter="agno",
            ))
            if _early is not None:
                if _early.status == "waiting_approval":
                    from fastapi.responses import JSONResponse
                    return JSONResponse(status_code=202, content={
                        "status": "waiting_approval", "run_id": _early.run_id,
                        "approval_id": _early.approval_id, "reason": _early.policy_reason,
                    })
                if _early.policy_action == "deny":
                    raise HTTPException(status_code=403, detail=_early.error or "Bloqueado pela politica.")
                raise HTTPException(status_code=503, detail=_early.error or "Execução bloqueada.")
            # NÃO chama start_run aqui: o run fica em `queued` e o worker assume a
            # custódia via kernel.continue_run() (agno_runtime.continue_governed).
            # É o que faz os gates rodarem no /loop da web — com admit() sozinho o
            # Evaluator nunca rodava, igual ao que o S7 mediu no `bauer run`.
        else:
            run = run_manager.create_run(
                session_id=sid, agent_id=request_agent_id,
                runtime_adapter="agno", input=run_input, status="running",
            )

        ctx = _new_context(active_router)
        _turn_client, _turn_model, _route = _resolve_turn_model(req.message, sid, request_agent_id)
        _publish_route(run.id, sid, request_agent_id, _route)
        _turn_provider, _turn_fallbacks = _agno_targets(loop_cfg, _route, _turn_model)

        from .autonomous_budget import loop_budget
        budget = loop_budget(
            max_minutes=limits["max_minutes"], max_tool_calls=limits["max_tool_calls"],
            max_cost_usd=limits["max_cost_usd"],
        )
        state_obj = LoopState(run_id=run.id, session_id=sid,
                              goal=req.message[:400], limits=limits)
        loop_registry().put(state_obj)

        @store.serialized(sid)
        def _loop_worker() -> None:
            from datetime import UTC as _UTC, datetime as _dt

            from .cost_meter import cost_sink
            from .tool_router import reset_runtime_ids, set_runtime_ids, set_policy_approval_wait, reset_policy_approval_wait
            ctx.messages = store.load(sid)
            _apply_request_context(ctx, resolved)
            cost = _TurnCostRecorder(sid)
            cost_token = cost_sink.set(cost)
            wait_token = set_policy_approval_wait(True)
            ids_token = set_runtime_ids(sid, run.id)
            last_cost = 0.0

            # ── Feedback AO VIVO durante a rodada ─────────────────────────────
            # Sem isto o card fica "mudo" em 'rodada 0' até a 1ª rodada terminar
            # (o /loop só atualizava ENTRE rodadas). Este sink — o mesmo do
            # /stream — empurra o texto parcial e a ferramenta corrente para o
            # state_obj, que o GET /loop/{id} devolve a cada poll. NÃO conta
            # tools aqui (o _on_round é a autoridade exata) — só mostra atividade.
            from .delta_stream import reset_sink, set_sink
            _live = {"text": ""}

            class _LoopLiveSink:
                def on_delta(self, chunk: str, **_meta) -> None:
                    _live["text"] += chunk
                    state_obj.last_text = _live["text"][-2000:]
                    state_obj.activity = "escrevendo resposta"

                def on_round(self) -> None:
                    _live["text"] = ""
                    state_obj.activity = "pensando"

                def on_tool(self, name: str) -> None:
                    try:
                        from .core.ux import tool_phase
                        state_obj.activity = tool_phase(name).label
                    except Exception:  # noqa: BLE001 — fallback p/ o nome cru
                        state_obj.activity = name

                def on_retry(self, attempt: int, delay_s: float) -> None:
                    state_obj.activity = (
                        f"Modelo temporariamente indisponível; nova tentativa {attempt} "
                        f"em aproximadamente {delay_s:.0f}s"
                    )
                    try:
                        event_bus.publish(
                            "agent.retry", run_id=run.id, session_id=sid,
                            agent_id=request_agent_id, status="retrying",
                            data={"attempt": attempt, "retry_after_s": round(delay_s, 2)},
                        )
                    except Exception:
                        _log.debug("loop retry activity unavailable", exc_info=True)

            sink_token = set_sink(_LoopLiveSink())

            def _turn():
                return run_agno_round(
                    loop_cfg, active_router, ctx, provider=_turn_provider, model=_turn_model,
                    fallbacks=_turn_fallbacks, run_id=run.id, agent_id=request_agent_id,
                    user_id="web", runtime_root=runtime_root, event_bus=event_bus,
                    chatgpt_client=_turn_client,
                )

            def _should_stop():
                if _loop_control.kill_switch_enabled():
                    return "kill_switch"
                current = run_manager.get_run(run.id)
                if current is not None and current.status == "cancelled":
                    return "cancelled"
                _sync_loop_cost()
                if budget.is_exhausted:
                    return "budget_exhausted"
                return None

            def _sync_loop_cost() -> None:
                nonlocal last_cost
                delta = cost.total_usd - last_cost
                last_cost = cost.total_usd
                try:
                    if delta > 0:
                        budget.consume_cost(delta)
                except Exception as exc:  # noqa: BLE001 — esgotou: o laço encerra
                    _log.debug("loop budget consume: %s", exc)

            def _on_round(n: int, text: str, tool_log: list) -> None:
                _sync_loop_cost()
                state_obj.rounds = n
                state_obj.tool_calls += len(tool_log)
                state_obj.cost_usd = round(cost.total_usd, 6)
                state_obj.last_text = (text or state_obj.last_text)[-2000:]
                state_obj.activity = ""  # rodada terminou; próxima começa em "pensando"
                store.save(sid, ctx.messages, workspace=_effective_ws(active_router))
                try:
                    event_bus.publish(
                        "loop.round.completed", run_id=run.id, session_id=sid,
                        agent_id=request_agent_id, status=str(n),
                        message=(text or "")[:200],
                        data={"round": n, "tool_calls": len(tool_log),
                              "cost_usd": state_obj.cost_usd},
                    )
                except Exception as exc:  # noqa: BLE001 — telemetria não para o loop
                    from .logging_config import log_suppressed
                    log_suppressed("serve.loop_round_event", exc)

            stop_reason, last_text, all_tools = "error", "", []
            total_tool_calls = 0

            def _rodar_rodadas(payload: dict) -> dict:
                """O laço como executor do Kernel — quem conclui é o Kernel."""
                nonlocal stop_reason, last_text, all_tools, total_tool_calls
                before_cost, before_calls = cost.total_usd, cost.calls
                feedback = (payload or {}).get("replan_feedback")
                if feedback:
                    ctx.add_user(f"A validação reprovou o resultado anterior: {feedback}\n"
                                 f"Corrija isso e conclua.")
                try:
                    with loop_control(active_router.workspace, _should_stop, budget).activate():
                        stop_reason, _r, last_text, all_tools = run_loop_rounds(
                            goal=req.message, ctx=ctx, turn_fn=_turn, budget=budget,
                            should_stop=_should_stop, on_round=_on_round,
                            max_rounds=limits.get("max_rounds"),
                        )
                except Exception as exc:
                    stop_reason, last_text, all_tools = "error", redact_text(str(exc)), getattr(exc, "partial_tool_log", [])
                total_tool_calls += len(all_tools)
                state_obj.tool_calls = total_tool_calls
                try:
                    store.save(sid, ctx.messages, workspace=_effective_ws(active_router))
                    session_manager.touch_session(sid, state={"last_run_id": run.id})
                except Exception as exc:  # noqa: BLE001 - persistence belongs to executor
                    stop_reason, last_text = "error", redact_text(str(exc))
                from .channel_governance import tools_usadas as _tools_usadas
                out = {"output": last_text, "tool_calls_count": len(all_tools),
                       "tools_usadas": _tools_usadas(all_tools),
                       "cost_estimate": round(cost.total_usd - before_cost, 6),
                       "llm_calls_count": cost.calls - before_calls,
                       "usage_known": cost.calls > before_calls and cost.usage_known}
                if stop_reason in ("kill_switch", "cancelled"):
                    # `cancelled` vem do _should_stop quando /loop/{id}/stop foi
                    # chamado: é decisão do usuário, não falha. Mapear para failed
                    # faria o Kernel sobrescrever o `cancelled` já persistido.
                    return {**out, "status": "cancelled",
                            "error": ("runtime kill switch ativo"
                                      if stop_reason == "kill_switch"
                                      else "cancelado pelo usuário")}
                if stop_reason in ("completed", "budget_exhausted", "max_rounds"):
                    # Bater um limite de segurança NÃO é falha — é o guardrail
                    # funcionando, e o run continua `completed` (semântica que a
                    # UI usa para dizer "limite atingido", não "falhou").
                    return out
                error = f"loop parou: {stop_reason}"
                if stop_reason == "objetivo_pendente":
                    error = "o agente encerrou sem cumprir o objetivo"
                if stop_reason == "provider_error" and last_text.strip():
                    # Sprint 78: o motivo real aparece no run (painel), não só no relatório.
                    error = f"{error} — {last_text.strip()[:300]}"
                return {**out, "status": "failed", "error": error}

            try:
                from .agno_runtime import continue_governed
                _gov = continue_governed(_kernel, run.id, _rodar_rodadas)
                if (_kernel is not None and not _gov.ok
                        and stop_reason == "completed"):
                    # gate reprovou o que o laço julgava concluído
                    stop_reason = "validacao_reprovou"
                    last_text = last_text or (_gov.error or "")
            except BaseException as exc:  # noqa: BLE001 — thread nunca morre muda
                stop_reason, last_text, all_tools = "error", redact_text(str(exc)), []
            finally:
                reset_sink(sink_token)
                cost_sink.reset(cost_token)
                reset_runtime_ids(ids_token)
                reset_policy_approval_wait(wait_token)
                state_obj.activity = ""

            _record_turn_budget(cost, run.id, request_agent_id)
            if _kernel is None:
                run_manager.update_run(
                    run.id, cost_estimate=round(cost.total_usd, 6),
                    llm_calls_count=cost.calls, usage_known=bool(cost.calls) and cost.usage_known,
                    tool_calls_count=total_tool_calls,
                )
            try:
                _metrics.tool_calls_total += total_tool_calls
                state_obj.stop_reason = stop_reason
                state_obj.cost_usd = round(cost.total_usd, 6)
                state_obj.last_text = (last_text or state_obj.last_text)[-2000:]
                state_obj.finished_at = _dt.now(_UTC).isoformat()
                # Governado: o Kernel JÁ fechou o run (continue_governed). Aqui só
                # se traduz o desfecho para o estado que a UI mostra — reescrever o
                # run seria o caller decidindo de novo, que é o que a custódia
                # existe para impedir.
                _governado = _kernel is not None
                current = run_manager.get_run(run.id)
                if current is not None and current.status == "cancelled":
                    state_obj.state = "stopped"
                elif stop_reason == "completed":
                    state_obj.state = "completed"
                    if not _governado:
                        run_manager.complete_run(
                            run.id,
                            output={"response": _format_server_response(last_text)},
                            tool_calls_count=state_obj.tool_calls,
                            cost_estimate=round(cost.total_usd, 6),
                        )
                elif stop_reason == "kill_switch":
                    state_obj.state = "stopped"
                    if not _governado:
                        run_manager.update_run(run.id, status="cancelled",
                                               error="runtime kill switch ativo")
                elif stop_reason in ("budget_exhausted", "max_rounds"):
                    # Atingir um limite de segurança NÃO é falha — é o guardrail
                    # funcionando. Estado próprio ("limit") + qual limite estourou,
                    # para a UI dizer o que aumentar em vez de um "Falhou" alarmante.
                    state_obj.state = "limit"
                    dim = budget.exhausted_dimension() if stop_reason == "budget_exhausted" else "nº de rodadas"
                    state_obj.stop_reason = f"limite de {dim} atingido" if dim else "limite atingido"
                    if not _governado:
                        run_manager.complete_run(
                            run.id,
                            output={"response": _format_server_response(last_text)},
                            tool_calls_count=state_obj.tool_calls,
                            cost_estimate=round(cost.total_usd, 6),
                        )
                elif stop_reason == "validacao_reprovou":
                    # o gate do Kernel derrubou um "completed" do laço
                    state_obj.state = "failed"
                else:
                    state_obj.state = "failed"
                    if not _governado:
                        run_manager.fail_run(run.id, f"loop parado: {stop_reason}")
            except Exception:  # noqa: BLE001
                _log.exception("Falha ao finalizar loop (run %s)", run.id)

        _threading.Thread(target=_loop_worker, name=f"bauer-loop:{sid[:8]}",
                          daemon=True).start()

        return {"run_id": run.id, "session_id": sid, "status": "running",
                "limits": limits}

    @app.post("/loop")
    def loop_start(req: LoopStartRequest, _: None = Depends(_verify_key)):
        return _start_loop_impl(req)

    @app.get("/loop/{run_id}")
    def loop_status(run_id: str, _: None = Depends(_verify_key)):
        from .serve_loop import loop_registry
        from .approval_presentation import approval_summary

        run = run_manager.get_run(run_id)
        state = loop_registry().get(run_id)
        if state is None and run is None:
            raise HTTPException(status_code=404, detail=f"Loop '{run_id}' nao encontrado.")
        result = state.to_dict() if state is not None else {
            "run_id": run.id, "session_id": run.session_id, "state": run.status,
            "stop_reason": run.error, "rounds": None,
            "tool_calls": run.tool_calls_count, "cost_usd": run.cost_estimate,
            "last_text": (run.output or {}).get("response", ""),
        }
        if run is not None and run.status == "waiting_approval":
            result["state"] = "waiting_approval"
        result["approvals"] = [
            {"id": record.id, "run_id": record.run_id, "session_id": record.session_id,
             "operation": record.operation, "tool_name": record.tool_name,
             "reason": record.reason, "risk_level": record.risk_level,
             "status": record.status, "scope": record.scope,
             "summary": approval_summary(record)}
            for record in approval_manager.list() if record.run_id == run_id
        ]
        return result

    @app.post("/loop/{run_id}/stop")
    def loop_stop(run_id: str, _: None = Depends(_verify_key)):
        run = run_manager.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Loop '{run_id}' nao encontrado.")
        run_manager.cancel_run(run_id)
        return {"run_id": run_id, "status": "cancelling",
                "detail": "O loop para entre rodadas (a rodada corrente termina)."}

    @app.get("/loops")
    def loops_list(_: None = Depends(_verify_key)):
        from .serve_loop import loop_registry
        return {"loops": [s.to_dict() for s in loop_registry().list()]}

    from .server_openai import OpenAIRouteDependencies, build_openai_router

    app.include_router(build_openai_router(OpenAIRouteDependencies(
        verify_key=_verify_key,
        store=store,
        session_manager=session_manager,
        run_manager=run_manager,
        kernel=_kernel,
        router=router,
        metrics=_metrics,
        state=_state,
        new_context=_new_context,
        resolve_request_context=_resolve_request_context,
        effective_workspace=_effective_ws,
        apply_request_context=_apply_request_context,
        resolve_turn_model=_resolve_turn_model,
        publish_selected_skill=_publish_selected_skill,
        publish_route=_publish_route,
        format_response=_format_server_response,
        turn_cost_recorder=_TurnCostRecorder,
        record_turn_budget=_record_turn_budget,
        run_agno_turn=_run_agno_turn,
        logger=_log,
    )))

    # --- Seleção automática após OAuth OpenAI -------------------------------
    # O CLI constrói ChatGPTBackendClient diretamente. O Serve precisa fazer o
    # mesmo quando o callback termina; caso contrário o estado continua no
    # modelo local ou o switch usa um OpenAIClient genérico incompatível com o
    # access token pessoal do ChatGPT.
    def _on_openai_auth_connected() -> str | None:
        if config_path is None:
            return "OpenAI conectada, mas o Serve não possui config_path para selecionar o modelo."
        if not _provider_allowed("openai"):
            # A credencial fica guardada (nada sai da máquina por isso); só a
            # troca automática de modelo é recusada enquanto `--local` vale.
            return ("OpenAI conectada, mas o Serve está em --local: o modelo local "
                    "foi mantido. Reinicie sem --local para usar a OpenAI.")
        from .auxiliary_client import _build_client_for_provider
        from .config_loader import load_config

        cfg = load_config(config_path)
        new_client = _build_client_for_provider("openai", "gpt-5.6-luna", cfg)
        if new_client is None:
            return (
                "OpenAI conectada, mas o cliente ChatGPT não pôde ser construído; "
                "verifique a assinatura/conta."
            )
        _state["client"] = new_client
        _state["provider"] = "openai"
        _state["model"] = "gpt-5.6-luna"
        requested_context = applied_context
        try:
            requested_context = int(cfg.model.requested_context)
        except (AttributeError, TypeError, ValueError):
            requested_context = applied_context
        _state["applied_context"] = resolver_contexto_aplicado(
            "openai", requested_context
        )
        _save_selection()
        return None

    # --- Desktop API (SPA das 8 telas) ------------------------------------------
    try:
        from .autopilot_panel import AutopilotPanel
        from .desktop_api import build_desktop_router

        # workspace/config REAIS deste serve — sem isso o router usa defaults
        # relativos ao cwd e o Kanban/Projetos leem um workspace diferente do
        # que as tools kanban_*/write_file do chat escrevem.
        _dsk_workspace = getattr(router, "workspace", None)

        def _kanban_project_workspace(pid: "str | None") -> Path:
            # Mesma resolução do chat (Fase 1): project_id explícito > ativo
            # global > default. Sem sessão aqui (o painel não tem session_id),
            # então passa sid=None — cai direto no ativo global do registry.
            proj_router, _ = _resolve_project_router(None, pid)
            return Path(proj_router.workspace)

        app.include_router(build_desktop_router(
            verify_key=_verify_key,
            runtime_root=runtime_root,
            get_workspace=(lambda: _dsk_workspace) if _dsk_workspace else None,
            get_config_path=(lambda: config_path) if config_path else None,
            resolve_project_workspace=_kanban_project_workspace,
            kernel=_kernel,
            scheduled_tasks=app.state.scheduled_tasks,
            card_detail=CardDetailer(_read_only_turn) if _kernel is not None else None,
            card_runner=card_runner,
            autopilot=AutopilotPanel(runtime_root, lambda: Path(config_path or "config.yaml"),
                                     blocked=_runtime_control.kill_switch_enabled),
            approvals=approval_manager,
            on_openai_auth_connected=_on_openai_auth_connected,
                    start_loop=(lambda message, project_id, workspace_override: _start_loop_impl(
                LoopStartRequest(message=message, project_id=project_id), workspace_override,
            )),
        ))
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("bauer.server").warning(
            "Desktop API não montada: %s", exc
        )

    # WEB-10: o ÚLTIMO add_middleware é o mais externo — o corte de bytes
    # acontece antes de qualquer outro middleware, parser JSON/multipart ou
    # dependência de rota ler o corpo.
    from .server_body_limit import BodySizeLimitMiddleware
    app.add_middleware(BodySizeLimitMiddleware)

    return app


def run_server(
    app,
    host: str = "0.0.0.0",
    port: int = 8000,
    pid_file: "Path | None" = None,
) -> None:
    import os
    from pathlib import Path as _Path
    _require_fastapi()
    import uvicorn
    if pid_file is not None:
        _Path(pid_file).parent.mkdir(parents=True, exist_ok=True)
        _Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")
    mcp_server = None
    if (mcp_app := getattr(getattr(app, "state", None), "mcp_app", None)) is not None:
        from .mcp_server import DEFAULT_PORT, serve_in_background

        mcp_server = serve_in_background(
            mcp_app, os.environ.get("BAUER_MCP_HOST", "127.0.0.1"), int(os.environ.get("BAUER_MCP_PORT", DEFAULT_PORT)))
    scheduled = getattr(getattr(app, "state", None), "scheduled_tasks", None)
    recovery = getattr(getattr(app, "state", None), "turn_recovery", None)
    if recovery is not None:
        recovery.start()
    if (recover_cards := getattr(getattr(app, "state", None), "recover_cards", None)) is not None:
        import threading

        threading.Thread(target=recover_cards, name="bauer-cards-recover", daemon=True).start()
    if (recover_autopilot := getattr(getattr(app, "state", None), "recover_autopilot", None)) is not None:
        import threading

        threading.Thread(target=recover_autopilot, name="bauer-autopilot-recover", daemon=True).start()
    if scheduled is not None:
        scheduled.start()
    try:
        uvicorn.run(app, host=host, port=port)
    finally:
        if scheduled is not None:
            scheduled.stop()
        if (cards := getattr(getattr(app, "state", None), "card_runner", None)) is not None:
            cards.close()
        if mcp_server is not None:
            mcp_server.should_exit = True
        if pid_file is not None:
            try:
                _Path(pid_file).unlink(missing_ok=True)
            except OSError:
                pass
