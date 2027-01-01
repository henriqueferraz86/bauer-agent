"""Desktop API — endpoints REST/SSE que alimentam o Bauer Agent Desktop (SPA).

O `bauer serve` (server.py) já expõe chat/stream/models/sessions. Este módulo
adiciona um ``APIRouter`` montado em ``/api`` com os grupos que as 8 telas do
desktop precisam — todos *reusando* módulos existentes, sem reescrever lógica:

  Projetos   → projects_registry
  Kanban     → workspace_manager.WorkspaceManager.list_tasks()
  Modelos    → models_dev.catalog_models()
  Gateway    → config_loader + gateway_service.read_process_status()
  Obs        → cost_tracker (cost_history.jsonl) + otel (spans.jsonl)
  Config     → config_admin + config_profiles
  Logs       → tail de logs/*.log

O router recebe `verify_key` (dependency de auth do server) e resolvers de
workspace/config injetáveis — assim os endpoints derivam o projeto ativo ao vivo
e os testes podem apontar para diretórios temporários.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4


# ---------------------------------------------------------------------------
# Helpers (puros — testáveis isoladamente)
# ---------------------------------------------------------------------------

_SECRET_RE = re.compile(r"(key|token|secret|password|api_key)", re.IGNORECASE)
_SAFE_LOG_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
logger = logging.getLogger(__name__)


# Padrões de nome de modelos de EMBEDDING — geram vetores, não conversam. O
# Ollama recusa /api/chat neles (HTTP 400), então não fazem sentido no seletor
# de modelo de chat e são filtrados do catálogo.
_EMBEDDING_HINTS = ("embed", "bge", "minilm", "gte-", "e5-", "nomic-embed")


def _looks_like_embedding(name: str) -> bool:
    low = name.lower()
    return any(hint in low for hint in _EMBEDDING_HINTS)


def _ollama_installed(get_config_path: Callable[[], Path]) -> List[Dict[str, Any]]:
    """Modelos Ollama LOCAIS de CHAT instalados, formatados como itens de catálogo.

    O catálogo do Desktop vem do models.dev (só cloud), então os modelos que o
    usuário baixou no Ollama nunca apareciam como provider selecionável. Esta
    helper os expõe com o mesmo shape do catálogo (id/provider/is_free), para
    unificar as duas fontes. Modelos de EMBEDDING são omitidos — não conversam,
    e selecioná-los para chat dava HTTP 400. Retorna [] se o Ollama estiver
    offline ou o config não puder ser lido — nunca levanta (o catálogo cloud
    segue funcionando).
    """
    try:
        from .config_loader import load_config
        from .ollama_client import OllamaClient

        cfg = load_config(get_config_path())
        oc = OllamaClient(
            host=cfg.ollama.host,
            timeout_seconds=min(int(getattr(cfg.ollama, "timeout_seconds", 30)), 3),
            api_key=getattr(cfg.ollama, "api_key", ""),
        )
        return [
            {
                "id": m["name"],
                "provider": "ollama",
                "is_free": True,          # modelo local: sem custo por token
                "cost": {},
                "local": True,
                "size_bytes": m.get("size_bytes", 0),
            }
            for m in oc.list_models_with_sizes()
            if not _looks_like_embedding(m["name"])
        ]
    except Exception:
        return []


def _mask_secrets(node: Any) -> Any:
    """Mascara recursivamente valores de chaves sensíveis num dict de config."""
    if isinstance(node, dict):
        out: Dict[str, Any] = {}
        for k, v in node.items():
            if isinstance(v, (dict, list)):
                out[k] = _mask_secrets(v)
            elif _SECRET_RE.search(str(k)) and v:
                s = str(v)
                out[k] = (s[:4] + "…") if len(s) > 4 else "•••"
            else:
                out[k] = v
        return out
    if isinstance(node, list):
        return [_mask_secrets(x) for x in node]
    return node


def _day_start(ts: float) -> float:
    """Epoch da meia-noite local do dia de `ts`."""
    lt = time.localtime(ts)
    midnight = (lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)
    return time.mktime(midnight)


def _read_jsonl(path: Path, limit: int = 0) -> List[Dict[str, Any]]:
    """Lê um JSONL defensivamente. `limit` > 0 retorna só as últimas N linhas."""
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    if limit > 0:
        lines = lines[-limit:]
    out: List[Dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if isinstance(rec, dict):
                out.append(rec)
        except json.JSONDecodeError:
            continue
    return out


def _percentile(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round((pct / 100.0) * (len(s) - 1)))))
    return round(s[k], 2)


def run_durations_ms(runtime_root: Path) -> List[float]:
    """Duração wall-clock (ms) das runs terminais, de started_at→finished_at.

    Fonte de latência para p50/p95 quando o serve não emite spans de tracing
    (que é o caso: o serve registra runs/eventos, não spans OTel). Cai em
    updated_at quando finished_at não foi gravado. Best-effort — timestamps
    ilegíveis são pulados."""
    from datetime import datetime

    try:
        from .core.runtime.run_manager import TERMINAL_RUN_STATUSES, RunManager
    except Exception:  # noqa: BLE001
        return []

    def _parse(ts: Any) -> Optional[datetime]:
        if not ts:
            return None
        try:
            return datetime.fromisoformat(str(ts))
        except (ValueError, TypeError):
            return None

    out: List[float] = []
    try:
        runs = RunManager(root=runtime_root).list_runs()
    except Exception:  # noqa: BLE001
        return []
    for run in runs:
        if getattr(run, "status", None) not in TERMINAL_RUN_STATUSES:
            continue
        start = _parse(getattr(run, "started_at", None))
        end = _parse(getattr(run, "finished_at", None)) or _parse(getattr(run, "updated_at", None))
        if start is None or end is None:
            continue
        ms = (end - start).total_seconds() * 1000.0
        if ms >= 0:
            out.append(ms)
    return out


def cost_summary(cost_file: Path, *, now: Optional[float] = None) -> Dict[str, Any]:
    """Resumo de custo/tokens do dia + acumulado, a partir do cost_history.jsonl."""
    now = now if now is not None else time.time()
    midnight = _day_start(now)
    recs = _read_jsonl(cost_file)
    today = [r for r in recs if float(r.get("ts", 0)) >= midnight]
    sessions = {r.get("session_id") for r in today if r.get("session_id")}
    return {
        "cost_today_usd": round(sum(float(r.get("cost_usd", 0)) for r in today), 6),
        "tokens_today": sum(int(r.get("total_tokens", 0)) for r in today),
        "calls_today": len(today),
        "sessions_today": len(sessions),
        "cost_total_usd": round(sum(float(r.get("cost_usd", 0)) for r in recs), 6),
    }


def cost_by_model(cost_file: Path) -> List[Dict[str, Any]]:
    """Breakdown de custo agregado por modelo (desc)."""
    recs = _read_jsonl(cost_file)
    agg: Dict[str, Dict[str, Any]] = {}
    for r in recs:
        model = r.get("model") or "unknown"
        a = agg.setdefault(model, {"model": model, "cost_usd": 0.0, "total_tokens": 0, "calls": 0})
        a["cost_usd"] += float(r.get("cost_usd", 0))
        a["total_tokens"] += int(r.get("total_tokens", 0))
        a["calls"] += 1
    for a in agg.values():
        a["cost_usd"] = round(a["cost_usd"], 6)
    return sorted(agg.values(), key=lambda x: x["cost_usd"], reverse=True)


def _http_ok(url: str, timeout: float = 2.0) -> bool:
    import httpx

    try:
        return httpx.get(url, timeout=timeout).status_code == 200
    except Exception:  # noqa: BLE001
        return False


def _validate_live_secret(
    key: str, value: str, *, http_get: Optional[Callable[..., Any]] = None,
) -> Optional[str]:
    """Checagem melhor-esforço contra o provedor real do token/chave salvo.

    Devolve uma mensagem só quando a credencial está CONFIRMADAMENTE errada
    (resposta explícita do provedor) — nunca por rede instável/timeout, pois
    um falso positivo aqui bloquearia um salvamento legítimo. Existe porque
    um token do Telegram ou uma chave da OpenRouter inválidos hoje são
    aceitos em silêncio e só aparecem como erro bem depois, no meio de outra
    tarefa (um bot que nunca responde, um 401 confuso de outro provider).
    """
    get = http_get or __import__("httpx").get
    k = key.strip().upper()
    try:
        if k == "TELEGRAM_BOT_TOKEN" or key.strip().lower() == "telegram.bot_token":
            r = get(f"https://api.telegram.org/bot{value}/getMe", timeout=5.0)
            if r.status_code == 401:
                return "token do Telegram inválido (API respondeu 401) — confira em @BotFather"
        elif k == "OPENROUTER_API_KEY":
            r = get(
                "https://openrouter.ai/api/v1/auth/key",
                headers={"Authorization": f"Bearer {value}"}, timeout=5.0,
            )
            if r.status_code == 401:
                return "chave da OpenRouter inválida (API respondeu 401)"
            if r.status_code == 200 and r.json().get("data", {}).get("is_provisioning_key"):
                return (
                    "essa é uma chave de PROVISIONING da OpenRouter (só gerencia outras "
                    "chaves, não serve para chat) — gere uma chave normal em "
                    "openrouter.ai/settings/keys"
                )
    except Exception:  # noqa: BLE001 — rede indisponível não bloqueia o salvamento
        return None
    return None


def wait_for_health(
    url: str,
    *,
    timeout: float = 20.0,
    interval: float = 0.3,
    _probe: Optional[Callable[[str], bool]] = None,
) -> bool:
    """Poll ``url`` até responder 200 (ou estourar ``timeout``). Testável via ``_probe``."""
    probe = _probe or _http_ok
    deadline = time.time() + timeout
    while time.time() < deadline:
        if probe(url):
            return True
        time.sleep(interval)
    return False


def tail_log(log_path: Path, lines: int = 200) -> List[str]:
    if not log_path.exists():
        return []
    try:
        content = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return content[-max(1, lines):]


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------

def _default_config_path() -> Path:
    return Path("config.yaml")


def _default_workspace() -> Path:
    try:
        from .config_loader import load_config

        cfg = load_config("config.yaml")
        ws = Path(cfg.agent.workspace)
        return ws if ws.is_absolute() else (Path.cwd() / ws)
    except Exception:  # noqa: BLE001
        return Path.cwd() / "workspace"


def build_desktop_router(
    *,
    verify_key: Optional[Callable] = None,
    get_config_path: Optional[Callable[[], Path]] = None,
    get_workspace: Optional[Callable[[], Path]] = None,
    resolve_project_workspace: Optional[Callable[[Optional[str]], Path]] = None,
    cost_file: Optional[Path] = None,
    spans_file: Optional[Path] = None,
    runtime_root: Optional[Path] = None,
    logs_dir: Optional[Path] = None,
    start_loop: Optional[Callable[[str, Optional[str], Optional[Path]], Dict[str, Any]]] = None,
    kernel: Any | None = None,
    scheduled_tasks: Any | None = None,
    card_detail: Any | None = None,
    card_runner: Any | None = None,
    autopilot: Any | None = None,
    approvals: Any | None = None,
    openai_auth_broker: Any | None = None,
    on_openai_auth_connected: Optional[Callable[[], str | None]] = None,
):
    """Monta o APIRouter ``/api`` do desktop. Tudo opcional/injetável p/ testes.

    ``resolve_project_workspace(project_id) -> Path``: quando fornecido, o
    ``/api/kanban`` usa a MESMA resolução de projeto do chat (project_id
    explícito > projeto ativo global > workspace default) para ler o board da
    pasta do projeto — sem isso, o painel lê sempre o TASKS.md do workspace
    raiz do serve, e as tarefas criadas por projeto (Fase 1) não aparecem.
    """
    from fastapi import APIRouter, Body, Depends, HTTPException, Query

    get_config_path = get_config_path or _default_config_path
    get_workspace = get_workspace or _default_workspace
    _cost_file = cost_file or (Path.home() / ".bauer" / "cost_history.jsonl")
    _spans_file = spans_file or (Path.home() / ".bauer" / "traces" / "spans.jsonl")
    _runtime_root = runtime_root or (Path.cwd() / "memory" / "runtime")
    _logs_dir = logs_dir or (Path.cwd() / "logs")
    _team_kernel = kernel
    if openai_auth_broker is None:
        from .openai_browser_auth import OpenAIBrowserAuthBroker

        openai_auth_broker = OpenAIBrowserAuthBroker(
            on_connected=on_openai_auth_connected,
        )
    _openai_auth = openai_auth_broker

    try:
        from .config_loader import ContinuousAutonomySection, load_config
        from .continuous_autonomy import sync_discovered_docker_targets

        # O inventário é apenas cadastrado no boot. Os alvos entram pausados;
        # nenhuma sondagem ou recuperação começa sem ativação explícita.
        sync_discovered_docker_targets(get_config_path())

        _continuous_config = load_config(get_config_path()).continuous_autonomy
    except Exception:  # noqa: BLE001 - the dashboard remains usable with defaults
        from .config_loader import ContinuousAutonomySection

        _continuous_config = ContinuousAutonomySection()
    from .continuous_autonomy import ContinuousAutonomy

    _continuous = ContinuousAutonomy(root=_runtime_root, config=_continuous_config)

    def _team_orchestrator():
        """Retorna o orquestrador Agno compartilhando a governança do server."""
        nonlocal _team_kernel
        if _team_kernel is None:
            try:
                from .config_loader import load_config
                from .agno_runtime import build_governance

                cfg = load_config(get_config_path())
                _team_kernel = build_governance(
                    cfg, root=str(_runtime_root), workspace=str(get_workspace()),
                )
            except Exception as exc:  # noqa: BLE001 - mantém o painel consultável
                logger.debug("team kernel unavailable: %s", exc)
        from .core.runtime import AgnoTeamOrchestrator

        return AgnoTeamOrchestrator(
            kernel=_team_kernel,
            config=getattr(_team_kernel, "config", None),
            root=_runtime_root,
        )

    def _kanban_workspace(project_id: Optional[str]) -> Path:
        """Workspace do board a exibir: projeto resolvido, com fallback seguro
        para o workspace default do serve."""
        if resolve_project_workspace is not None:
            try:
                return resolve_project_workspace(project_id)
            except Exception as exc:  # noqa: BLE001 — nunca derruba o painel
                if project_id:  # o quadro de outro projeto no lugar do pedido enganaria
                    raise HTTPException(status_code=404, detail="Projeto não encontrado.") from exc
                logger.debug("kanban: resolução de projeto falhou; usando default")
        return get_workspace()

    deps = [Depends(verify_key)] if verify_key else []
    router = APIRouter(prefix="/api", dependencies=deps, tags=["desktop"])

    @router.on_event("shutdown")
    def _shutdown_continuous_autonomy() -> None:
        _continuous.close()
        _openai_auth.close()

    # ── Projetos ──────────────────────────────────────────────────────────
    from . import projects_registry as pr

    @router.get("/projects")
    def list_projects():
        # Auto-descoberta: pastas de projeto do workspace entram no registro
        # (idempotente) — sem isso a tela fica vazia até adicionar à mão.
        try:
            pr.sync_workspace_projects(get_workspace())
        except Exception as exc:  # noqa: BLE001
            logger.debug("projects sync failed: %s", exc)
        return {"projects": pr.list_projects(), "active": pr.get_active()}

    @router.post("/projects")
    def add_project(body: dict = Body(...)):
        path = (body.get("path") or "").strip()
        if not path:
            raise HTTPException(status_code=400, detail="Campo 'path' obrigatório.")
        try:
            return pr.add_project(path, body.get("name"))
        except (NotADirectoryError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/projects/{pid}/activate")
    def activate_project(pid: str):
        if not pr.set_active(pid):
            raise HTTPException(status_code=404, detail=f"Projeto '{pid}' não encontrado.")
        return {"active": pid}

    @router.delete("/projects/{pid}")
    def delete_project(pid: str):
        if not pr.remove_project(pid):
            raise HTTPException(status_code=404, detail=f"Projeto '{pid}' não encontrado.")
        return {"removed": pid}

    @router.get("/projects/{pid}/stats")
    def project_stats(pid: str):
        return pr.project_stats(pid)

    # ── Autopilot por projeto ─────────────────────────────────────────────
    def _autopilot(action: Callable[[Any], Any]) -> Any:
        from .autopilot_panel import AutopilotConflict
        from .autopilot_run import AutopilotRunError

        if autopilot is None:
            raise HTTPException(status_code=503, detail="O autopilot não está disponível neste servidor.")
        try:
            return action(autopilot)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Não encontrado.") from exc
        except AutopilotConflict as exc:
            shown = ", ".join(exc.files[:5]) + (f" e mais {len(exc.files) - 5}" if len(exc.files) > 5 else "")
            raise HTTPException(status_code=409, detail=f"{exc} {shown}".strip()) from exc
        except AutopilotRunError as exc:
            text = str(exc)
            raise HTTPException(status_code=400, detail=text[:1].upper() + text[1:] + ".") from exc

    def _autopilot_project(pid: str) -> Path:
        project = pr.get_project(pid)
        if project is None or not Path(project["path"]).is_dir():
            raise HTTPException(status_code=404, detail="Projeto não encontrado.")
        return Path(project["path"])

    @router.get("/projects/{pid}/autopilot")
    def autopilot_project(pid: str):
        project = _autopilot_project(pid)
        return _autopilot(lambda panel: panel.project_view(project))

    @router.post("/projects/{pid}/autopilot", status_code=201)
    def autopilot_start(pid: str, body: dict = Body(...)):
        """Liga o autopilot neste projeto. Nada aqui escreve na pasta original."""
        project = _autopilot_project(pid)
        return _autopilot(lambda panel: panel.start(project, body))

    @router.get("/autopilot/models")
    def autopilot_models():
        from .autopilot_panel import model_options
        from .config_loader import load_config

        return model_options(load_config(get_config_path()))

    @router.get("/autopilot/{run_id}")
    def autopilot_detail(run_id: str):
        return _autopilot(lambda panel: panel.detail(run_id))

    @router.get("/autopilot/{run_id}/diff")
    def autopilot_diff(run_id: str, path: str = Query(..., max_length=1000)):
        return _autopilot(lambda panel: panel.diff(run_id, path))

    @router.post("/autopilot/{run_id}/stop")
    def autopilot_stop(run_id: str):
        return _autopilot(lambda panel: panel.stop(run_id))

    @router.post("/autopilot/{run_id}/apply")
    def autopilot_apply(run_id: str, body: dict = Body(...)):
        files = body.get("files")
        if not isinstance(files, list) or not all(isinstance(name, str) for name in files):
            raise HTTPException(status_code=400, detail="Informe os arquivos a aplicar.")
        return _autopilot(lambda panel: panel.apply(run_id, files))

    @router.post("/autopilot/{run_id}/discard")
    def autopilot_discard(run_id: str):
        return _autopilot(lambda panel: panel.discard(run_id))

    # ── Kanban ────────────────────────────────────────────────────────────
    @router.get("/kanban")
    def kanban_board(
        project_id: str = Query("", description="projeto explicito (default: ativo global)"),
    ):
        """Falha de leitura é erro, não quadro vazio: vazio pareceria que as tarefas sumiram."""
        from .kanban_view import board_view
        from .workspace_manager_factory import get_workspace_manager

        workspace = _kanban_workspace(project_id or None)
        try:
            tasks = get_workspace_manager(workspace).list_tasks()
        except Exception as exc:  # noqa: BLE001
            logger.warning("kanban: leitura do quadro falhou: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="Não foi possível ler o quadro agora.") from exc
        project = pr.get_project(pr.project_id(workspace))
        live = (lambda task_id: card_runner.state(workspace, task_id)) if card_runner else None
        auto = card_runner.auto_state(workspace) if card_runner else None
        return {**board_view(tasks, workspace, live, auto), "can_run": card_runner is not None, "project": {"id": project["id"], "name": project["name"]} if project else None}

    @contextlib.contextmanager
    def _kanban_errors():
        from .card_detail import DetailUnavailable
        from .card_edit import CardBusy, CardConflict
        from .workspace_errors import WorkspaceError

        try:
            yield
        except (CardBusy, CardConflict, DetailUnavailable) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except WorkspaceError as exc:
            text = str(exc)
            if "nao encontrada" in text:
                raise HTTPException(status_code=404, detail="Este card não existe mais.") from exc
            raise HTTPException(status_code=400, detail=text) from exc

    def _kanban_manager(project_id: str):
        from .workspace_manager_factory import get_workspace_manager

        workspace = _kanban_workspace(project_id or None)
        return workspace, get_workspace_manager(workspace)

    def _card(task, workspace):
        from .kanban_view import card_view

        detail = card_detail.state(workspace, task.id) if card_detail else {"status": "", "since": "", "error": ""}
        live = card_runner.state(workspace, task.id) if card_runner else {}
        view, approval = card_view(task, workspace), None
        if card_runner and approvals and (live.get("run_id") or task.status == "BLOCKED"):
            from .card_runner import session_of
            from .kanban_view import approval_view

            approval = approval_view(approvals.list(), session_of(workspace, task.id), live.get("run_id", ""), task.status,
                                     since=view["runs"][0]["started_at"] if view["runs"] else "")
        return {**view, "detail": detail, "can_detail": card_detail is not None,
                "live": live, "approval": approval, "can_run": card_runner is not None}

    def _card_text(body: dict, key: str, limit: int) -> str | None:
        value = body.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or len(value) > limit:
            raise HTTPException(status_code=400, detail=f"Texto inválido ou maior que {limit} letras.")
        return value

    def _card_fields(body: dict) -> dict[str, str | None]:
        limits = {"title": 200, "description": 20_000, "priority": 20, "assignee": 80}
        return {key: _card_text(body, key, limit) for key, limit in limits.items()}

    @router.post("/kanban", status_code=201)
    def kanban_create(body: dict = Body(...), project_id: str = Query("")):
        """Nasce em "A fazer": criar um card não manda ninguém executá-lo."""
        from .card_edit import clean_changes

        workspace, manager = _kanban_manager(project_id)
        with _kanban_errors():
            fields = clean_changes({**_card_fields(body), "title": _card_text(body, "title", 200) or ""})
            return _card(manager.add_task(status="TODO", **fields), workspace)

    @router.get("/kanban/trash")
    def kanban_trash(project_id: str = Query("")):
        from .privacy import redact_data

        return {"cards": redact_data(_kanban_manager(project_id)[1].list_trash())}

    @router.post("/kanban/trash/{task_id}/restore")
    def kanban_restore(task_id: str, project_id: str = Query("")):
        workspace, manager = _kanban_manager(project_id)
        with _kanban_errors():
            return _card(manager.restore_task(task_id), workspace)

    @router.get("/kanban/{task_id}")
    def kanban_card(task_id: str, project_id: str = Query("")):
        workspace, manager = _kanban_manager(project_id)
        with _kanban_errors():
            return _card(manager.get_task(task_id), workspace)

    @router.put("/kanban/auto")
    def kanban_auto(body: dict = Body(...), project_id: str = Query("")):
        """Liga ou desliga o modo automático deste projeto e grava os limites do dia."""
        workspace, on = _kanban_workspace(project_id or None), body.get("on")
        cards, usd = body.get("max_cards"), body.get("max_usd")
        if not isinstance(on, bool) or type(cards) is not int or isinstance(usd, bool) or not isinstance(usd, (int, float)):
            raise HTTPException(status_code=400, detail="Informe se liga e os dois limites do dia.")
        with _kanban_errors():
            try:
                _runner().set_auto(workspace, on=on, max_cards=cards, max_usd=float(usd))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _runner().auto_state(workspace)

    @router.put("/kanban/{task_id}")
    def kanban_edit(task_id: str, body: dict = Body(...), project_id: str = Query("")):
        from .privacy import redact_data

        workspace, manager = _kanban_manager(project_id)
        with _kanban_errors():
            task = manager.get_task(task_id)
            # Campo que voltou como foi mostrado não mudou, mesmo com um segredo mascarado nele.
            fields = {key: value for key, value in _card_fields(body).items() if value != redact_data(getattr(task, key))}
            return _card(manager.edit_task(task.id, expected_revision=str(body.get("revision") or ""), **fields), workspace)

    @router.delete("/kanban/{task_id}")
    def kanban_delete(task_id: str, revision: str = Query(""), project_id: str = Query("")):
        with _kanban_errors():
            return {"deleted": _kanban_manager(project_id)[1].delete_task(task_id, expected_revision=revision).id}

    @router.post("/kanban/{task_id}/comments", status_code=201)
    def kanban_comment(task_id: str, body: dict = Body(...), project_id: str = Query("")):
        workspace, manager = _kanban_manager(project_id)
        text = _card_text(body, "text", 4000) or ""
        if not text.strip():
            raise HTTPException(status_code=400, detail="Escreva o comentário.")
        with _kanban_errors():
            return _card(manager.add_task_comment(task_id, text, "usuario"), workspace)

    @router.post("/kanban/{task_id}/detail", status_code=202)
    def kanban_detail(task_id: str, project_id: str = Query("")):
        from .card_edit import ensure_free

        if card_detail is None:
            raise HTTPException(status_code=503, detail="O agente não está disponível neste servidor.")
        workspace, manager = _kanban_manager(project_id)
        with _kanban_errors():
            task = manager.get_task(task_id)
            ensure_free(task, None)
            card_detail.start(workspace, manager, task)
            return _card(task, workspace)

    def _runner():
        if card_runner is None:
            raise HTTPException(status_code=503, detail="O agente não está disponível neste servidor.")
        return card_runner

    @router.post("/kanban/{task_id}/move")
    def kanban_move(task_id: str, body: dict = Body(...), project_id: str = Query("")):
        """Soltar em "Em andamento" chama o agente; nas outras colunas, só muda o lugar."""
        from .card_runner import CardBoard

        to, seen = str(body.get("to") or ""), str(body.get("from") or "")
        if to not in {"TODO", "READY", "IN_PROGRESS", "BLOCKED", "DONE"}:
            raise HTTPException(status_code=400, detail="Cards não podem ser movidos para esta coluna.")
        workspace, manager = _kanban_manager(project_id)
        with _kanban_errors():
            task_id = manager.get_task(task_id).id
            if to == "IN_PROGRESS":
                return _card(_runner().request(workspace, task_id, seen=seen), workspace)
            if to == "BLOCKED" and card_runner and card_runner.state(workspace, task_id):
                card_runner.stop(workspace, task_id)
                return _card(manager.get_task(task_id), workspace)
            return _card(CardBoard(workspace).move(task_id, to, seen=seen), workspace)

    @router.post("/kanban/{task_id}/run", status_code=202)
    def kanban_run(task_id: str, body: dict = Body(default={}), project_id: str = Query("")):
        """Executa ou continua. ``answer`` vira comentário; ``approval_id`` libera a ação que tinha vencido."""
        from .card_edit import ensure_free
        from .card_runner import session_of
        from .privacy import redact_text

        workspace, manager = _kanban_manager(project_id)
        runner, answer, grant = _runner(), (_card_text(body, "answer", 4000) or "").strip(), None
        with _kanban_errors():
            task = manager.get_task(task_id)
            ensure_free(task, None)
            if wanted := str(body.get("approval_id") or ""):
                record = approvals.get(wanted) if approvals else None
                if record is None or record.status != "expired" or record.session_id != session_of(workspace, task.id):
                    raise HTTPException(status_code=409, detail="Este pedido de aprovação não vale mais.")
                grant = {"operation": record.operation, "tool_name": record.tool_name, "payload_digest": record.payload_digest or "",
                         "action": redact_text(f"{record.tool_name} {json.dumps(record.payload, ensure_ascii=False, default=str)}"[:2000])}
            if answer:
                manager.add_task_comment(task.id, answer, "usuario")
            return _card(runner.request(workspace, task.id, grant=grant), workspace)

    @router.post("/kanban/{task_id}/stop")
    def kanban_stop(task_id: str, project_id: str = Query("")):
        workspace, manager = _kanban_manager(project_id)
        with _kanban_errors():
            _runner().stop(workspace, manager.get_task(task_id).id)
            return _card(manager.get_task(task_id), workspace)

    # ── Modelos (catálogo) ────────────────────────────────────────────────
    # Providers primários exibidos no filtro do Desktop (ordem de exibição)
    _PRIMARY_PROVIDERS = [
        "openrouter", "openai", "anthropic", "google", "groq",
        "mistral", "cohere", "deepseek", "nvidia", "azure",
        "github-models", "github-copilot", "huggingface", "togetherai",
        "fireworks-ai", "cerebras", "perplexity", "xai", "ollama-cloud",
        "opencode",
    ]

    @router.get("/models/providers")
    def models_providers():
        try:
            from .models_dev import catalog_models
            all_models = catalog_models()
        except Exception:
            all_models = []
        seen: dict[str, int] = {}
        for m in all_models:
            p = m.get("provider", "")
            if p:
                seen[p] = seen.get(p, 0) + 1
        # Modelos Ollama LOCAIS: fonte separada do catálogo cloud. Injeta como
        # provider "ollama" para que os modelos baixados apareçam no seletor.
        local_count = len(_ollama_installed(get_config_path))
        if local_count:
            seen["ollama"] = local_count
        # Ordena: primários primeiro (na ordem acima), depois demais por contagem desc.
        # ollama local vai na frente de tudo — é o provider default do Bauer.
        primary = [p for p in _PRIMARY_PROVIDERS if p in seen]
        if local_count:
            primary = ["ollama", *primary]
        others = sorted(
            [p for p in seen if p not in _PRIMARY_PROVIDERS and p != "ollama"],
            key=lambda p: -seen[p],
        )
        providers = primary + others[:20]
        return {"providers": providers, "counts": seen}

    @router.get("/models/catalog")
    def models_catalog(
        q: str = Query("", description="filtro de substring no id"),
        provider: str = Query("", description="filtrar por provider"),
        free: bool = Query(False, description="só modelos sem custo"),
        limit: int = Query(200, ge=1, le=2000),
        offset: int = Query(0, ge=0),
    ):
        if (provider or "").lower() == "ollama":
            # Provider local: fonte é o Ollama instalado, não o models.dev.
            models = _ollama_installed(get_config_path)
        else:
            try:
                from .models_dev import catalog_models

                models = catalog_models(provider=provider or None)
            except Exception:  # noqa: BLE001
                models = []
        if q:
            ql = q.lower()
            models = [m for m in models if ql in str(m.get("id", "")).lower()]
        if free:
            # Fonte única: o campo is_free do catálogo (models_dev._is_free_model).
            # Não reclassificar por cost==0 aqui — custo zero por token não
            # significa gratuito (modelos de áudio/imagem cobram por request).
            models = [m for m in models if m.get("is_free") is True]
        total = len(models)
        free_count = sum(1 for m in models if m.get("is_free"))
        page = models[offset:offset + limit]
        return {"total": total, "free_count": free_count, "models": page}

    # ── Gateway ───────────────────────────────────────────────────────────
    @router.get("/gateway/status")
    def gateway_status():
        out: Dict[str, Any] = {
            "telegram": False, "discord": False,
            "running": False, "pid": None, "uptime_s": None,
        }
        try:
            from .config_loader import load_config

            cfg = load_config(get_config_path())
            out["telegram"] = bool(getattr(cfg.telegram, "enabled", False))
            out["discord"] = bool(getattr(cfg.discord, "enabled", False))
        except Exception as exc:  # noqa: BLE001
            logger.debug("runtime dashboard config load failed: %s", exc)
        try:
            from .gateway_service import read_process_status

            pid, uptime, _mem = read_process_status(get_config_path().parent)
            out["pid"] = pid
            out["uptime_s"] = uptime
            out["running"] = pid is not None
        except Exception as exc:  # noqa: BLE001
            logger.debug("agents dashboard load failed: %s", exc)
        return out

    @router.post("/gateway/{action}")
    def gateway_control(action: str):
        if action not in ("start", "stop"):
            raise HTTPException(status_code=400, detail="Ação deve ser start ou stop.")
        try:
            from .gateway_service import GatewayServiceManager

            # Mesmo diretório que /gateway/status usa para achar o PID file —
            # sem isso o painel inicia um gateway e nunca o vê como rodando.
            mgr = GatewayServiceManager(project_dir=get_config_path().parent)
            msg = mgr.start() if action == "start" else mgr.stop()
            return {"action": action, "detail": msg}
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc))

    # ── Observabilidade ───────────────────────────────────────────────────
    @router.get("/obs/summary")
    def obs_summary():
        summary = cost_summary(_cost_file)
        spans = _read_jsonl(_spans_file, limit=2000)
        durations = [
            float(s["duration_ms"]) for s in spans
            if isinstance(s.get("duration_ms"), (int, float))
        ]
        # O serve não emite spans OTel → sem isto o p95 do painel ficava
        # eternamente "-". Fallback: latência wall-clock das runs terminais.
        if not durations:
            durations = run_durations_ms(_runtime_root)
        summary["p50_ms"] = _percentile(durations, 50)
        summary["p95_ms"] = _percentile(durations, 95)
        return summary

    @router.get("/obs/cost")
    def obs_cost():
        budget = None
        try:
            from .config_loader import load_config

            cfg = load_config(get_config_path())
            budget = getattr(getattr(cfg, "observability", None), "daily_budget_usd", None)
        except Exception:  # noqa: BLE001
            pass
        return {"by_model": cost_by_model(_cost_file), "daily_budget_usd": budget}

    @router.get("/obs/traces")
    def obs_traces(
        session: str = Query("", description="filtra por session/trace id"),
        limit: int = Query(200, ge=1, le=2000),
    ):
        spans = _read_jsonl(_spans_file, limit=limit * 4)
        if session:
            spans = [
                s for s in spans
                if session in (str(s.get("trace_id", "")), str(s.get("session_id", "")))
            ]
        return {"spans": spans[-limit:]}

    @router.get("/obs/runs")
    def obs_runs(limit: int = Query(50, ge=1, le=500)):
        from dataclasses import asdict

        from .core.runtime.run_manager import RunManager

        runs = RunManager(root=_runtime_root).list_runs()
        return {"runs": [asdict(run) for run in runs[-limit:]]}

    @router.get("/obs/runs/{run_id}/trace")
    def obs_run_trace(run_id: str):
        from .core.events import EventBus
        from .core.observability import RunTraceStore

        return RunTraceStore(EventBus(root=_runtime_root).store).get_trace(run_id)

    @router.get("/obs/runs/{run_id}/events")
    def obs_run_events(run_id: str):
        from .core.events import EventBus

        bus = EventBus(root=_runtime_root)
        return {"events": [EventBus.to_dict(event) for event in bus.list_events(run_id=run_id)]}

    @router.get("/obs/agent-activity")
    def obs_agent_activity(limit: int = Query(4000, ge=1, le=10000)):
        """Resumo recente por agente, correlacionado com o estado do run pai."""
        from .core.events import EventBus
        from .core.runtime.run_manager import RunManager

        bus = EventBus(root=_runtime_root)
        runs = RunManager(root=_runtime_root).list_runs()
        run_status = {run.id: run.status for run in runs}
        activity: dict[str, dict[str, Any]] = {}
        lifecycle = {"agent.started", "agent.completed", "agent.failed", "agent.cancelled"}
        activity_events = lifecycle | {
            "agent.message.sent", "tool.call.requested", "tool.call.completed",
            "tool.call.failed", "task.delegated",
        }

        for event in bus.list_events(limit=limit):
            agent_id = str(event.agent_id or "").strip()
            if not agent_id or event.event_type not in activity_events:
                continue
            item = activity.setdefault(agent_id, {
                "agent_id": agent_id,
                "status": "idle",
                "run_count": 0,
                "last_used_at": None,
                "current_run_id": None,
                "team_id": None,
                "last_event": None,
                "last_tool": None,
            })
            if event.event_type == "agent.started":
                item["run_count"] += 1
                item["last_used_at"] = event.timestamp
                if run_status.get(event.run_id) == "running":
                    item.update(status="running", current_run_id=event.run_id)
                    item["team_id"] = (event.data or {}).get("team_id")
            elif item.get("current_run_id") == event.run_id:
                terminal_status = "failed" if event.event_type == "agent.failed" else "idle"
                item.update(status=terminal_status, current_run_id=None)
            if event.event_type.startswith("tool.call"):
                item["last_tool"] = event.tool_name
            item["last_event"] = event.event_type
            item["last_event_at"] = event.timestamp

        # Terminal parent runs must not leave a member displayed as working if
        # Agno did not emit that member's terminal event before failing/cancelling.
        for item in activity.values():
            run_id = item.get("current_run_id")
            if run_id and run_status.get(run_id) != "running":
                item.update(status="idle", current_run_id=None)

        return {"agents": activity}
    # ── Teams Agno -------------------------------------------------------
    @router.get("/teams")
    def team_list():
        orchestrator = _team_orchestrator()
        return {
            "teams": [
                {
                    **team.to_dict(),
                    "members": [
                        orchestrator.agent_registry.get(agent_id).to_dict()
                        for agent_id in team.agents
                        if orchestrator.agent_registry.get(agent_id) is not None
                    ],
                }
                for team in orchestrator.team_registry.list()
            ],
            "default_orchestrator": "agno",
        }

    @router.get("/teams/{team_id}")
    def team_detail(team_id: str):
        orchestrator = _team_orchestrator()
        team = orchestrator.team_registry.get(team_id)
        if team is None:
            raise HTTPException(status_code=404, detail=f"time não encontrado: {team_id}")
        return {
            **team.to_dict(),
            "members": [
                orchestrator.agent_registry.get(agent_id).to_dict()
                for agent_id in team.agents
                if orchestrator.agent_registry.get(agent_id) is not None
            ],
        }

    @router.get("/teams/{team_id}/budget")
    def team_budget(team_id: str):
        orchestrator = _team_orchestrator()
        if orchestrator.team_registry.get(team_id) is None:
            raise HTTPException(status_code=404, detail=f"time não encontrado: {team_id}")
        return orchestrator.delegations.team_budget_status(team_id)

    # Sprint 62 (WEB-02): iniciar um time executa agents/tools e gasta custo,
    # então só via POST — o middleware de auth exige CSRF de toda sessão por
    # cookie em método mutável. Um GET de navegação cross-site (cookie
    # SameSite=Lax) não pode mais disparar orquestração; observar uma run já
    # iniciada continua em GET /teams/runs/{run_id}/events.
    @router.post("/teams/{team_id}/stream")
    def team_stream(team_id: str, body: dict = Body(...)):
        from fastapi.encoders import jsonable_encoder
        from fastapi.responses import StreamingResponse

        task = str(body.get("task") or "").strip()
        if not task:
            raise HTTPException(status_code=422, detail="task é obrigatório")
        session_id = str(body.get("session_id") or "")
        user_id = str(body.get("user_id") or "local-user")
        orchestrator = _team_orchestrator()
        if orchestrator.team_registry.get(team_id) is None:
            raise HTTPException(status_code=404, detail=f"time não encontrado: {team_id}")

        def _events():
            try:
                for event in orchestrator.stream(
                    team_id, task, session_id=session_id or None, user_id=user_id,
                ):
                    encoded = json.dumps(jsonable_encoder(event), ensure_ascii=False)
                    yield f"event: team\ndata: {encoded}\n\n"
            except Exception as exc:  # noqa: BLE001
                encoded = json.dumps({"error": str(exc)}, ensure_ascii=False)
                yield f"event: error\ndata: {encoded}\n\n"

        return StreamingResponse(
            _events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.post("/teams/{team_id}/runs")
    def team_run(team_id: str, body: dict = Body(...)):
        task = str(body.get("task") or body.get("message") or "").strip()
        if not task:
            raise HTTPException(status_code=422, detail="task é obrigatório")
        orchestrator = _team_orchestrator()
        if orchestrator.team_registry.get(team_id) is None:
            raise HTTPException(status_code=404, detail=f"time não encontrado: {team_id}")
        try:
            result = orchestrator.run(
                team_id,
                task,
                session_id=str(body.get("session_id") or "") or None,
                user_id=str(body.get("user_id") or "local-user"),
                estimated_cost_usd=float(body.get("estimated_cost_usd") or 0.0),
                autonomous=bool(body.get("autonomous", False)),
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - traduz falha de execução para API
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        payload = asdict(result)
        payload["ok"] = result.ok
        payload["team_id"] = team_id
        return payload

    @router.get("/teams/runs/{run_id}")
    def team_run_status(run_id: str):
        from .core.runtime.run_manager import RunManager

        run = RunManager(root=_runtime_root).get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"run não encontrada: {run_id}")
        return asdict(run)

    @router.get("/teams/runs/{run_id}/events")
    def team_run_events(run_id: str, limit: int = Query(300, ge=1, le=2000)):
        from .core.events import EventBus
        from .core.runtime.run_manager import RunManager

        if RunManager(root=_runtime_root).get_run(run_id) is None:
            raise HTTPException(status_code=404, detail=f"run não encontrada: {run_id}")
        bus = EventBus(root=_runtime_root)
        return {"events": [EventBus.to_dict(event) for event in bus.list_events(run_id=run_id, limit=limit)]}

    @router.post("/teams/runs/{run_id}/cancel")
    def team_run_cancel(run_id: str):
        from .core.runtime.run_manager import RunManager

        manager = RunManager(root=_runtime_root)
        if manager.get_run(run_id) is None:
            raise HTTPException(status_code=404, detail=f"run não encontrada: {run_id}")
        try:
            if _team_kernel is not None:
                _team_kernel.cancel(run_id)
            else:
                manager.cancel_run(run_id)
            run = manager.get_run(run_id)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return asdict(run) if run is not None else {"id": run_id, "status": "cancelled"}

    @router.get("/obs/approvals")
    def obs_approvals(status: str = Query("pending", description="pending | approved | denied")):
        from dataclasses import asdict

        from .core.policy import ApprovalManager

        return {"approvals": [asdict(record) for record in ApprovalManager(root=_runtime_root).list(status=status or None)]}

    @router.get("/events")
    def runtime_events(limit: int = Query(200, ge=1, le=2000)):
        from .core.events import EventBus

        bus = EventBus(root=_runtime_root)
        return {"events": [EventBus.to_dict(event) for event in bus.list_events(limit=limit)]}

    # ── Autonomia contínua ──────────────────────────────────────────────
    @router.post("/autonomy/targets")
    def autonomy_add_target(body: dict = Body(...)):
        import yaml

        from .config_admin import _read_raw_yaml
        from .config_loader import ContinuousAutonomyTarget, load_config

        name = str(body.get("name", "")).strip()
        target_type = str(body.get("type", "http_health")).strip()
        url = str(body.get("url", "")).strip()
        if not name or (target_type == "http_health" and not url):
            raise HTTPException(status_code=422, detail="name e url são obrigatórios para alvos HTTP")
        target_id = str(body.get("id", "")).strip()
        if not target_id:
            target_id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "target"
        try:
            interval_s = float(body.get("interval_s", 60))
            timeout_s = float(body.get("timeout_s", 5))
            expected_status = int(body.get("expected_status", 200))
            candidate = ContinuousAutonomyTarget.model_validate({
                "id": target_id, "name": name, "type": target_type, "url": url,
                "interval_s": interval_s, "timeout_s": timeout_s,
                "expected_status": expected_status, "enabled": bool(body.get("enabled", True)),
                "auto_recover": bool(body.get("auto_recover", False)),
                "recovery_action": body.get("recovery_action"),
                "container_name": body.get("container_name"),
                "process_name": body.get("process_name"),
                "process_command": body.get("process_command", []),
                "max_recovery_attempts": int(body.get("max_recovery_attempts", 2)),
                "recovery_cooldown_s": float(body.get("recovery_cooldown_s", 60)),
            })
            raw = _read_raw_yaml(get_config_path())
            if not isinstance(raw, dict):
                raw = {}
            section = raw.setdefault("continuous_autonomy", {})
            if not isinstance(section, dict):
                section = {}
                raw["continuous_autonomy"] = section
            targets = section.setdefault("targets", [])
            if not isinstance(targets, list):
                raise ValueError("continuous_autonomy.targets deve ser uma lista")
            if any(isinstance(item, dict) and item.get("id") == candidate.id for item in targets):
                raise ValueError(f"já existe um alvo com id '{candidate.id}'")
            targets.append(candidate.model_dump())
            config_path = Path(get_config_path())
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_path.write_text(
                yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, default_flow_style=False),
                encoding="utf-8",
            )
            refreshed = load_config(config_path).continuous_autonomy
            _continuous.reload_config(refreshed)
            return {"target": candidate.model_dump(), "configured_targets": len(refreshed.targets)}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/autonomy/status")
    def autonomy_status():
        status = _continuous.status()
        status["config_enabled"] = bool(getattr(_continuous.config, "enabled", False))
        return status

    @router.post("/autonomy/enabled")
    def autonomy_set_enabled(body: dict = Body(...)):
        """Persiste e aplica o interruptor global da autonomia contínua."""
        import yaml

        from .config_admin import _read_raw_yaml
        from .config_loader import ConfigError, load_config

        enabled = body.get("enabled") if isinstance(body, dict) else None
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=422, detail="enabled deve ser booleano")

        config_path = Path(get_config_path())
        raw = _read_raw_yaml(config_path)
        section = raw.setdefault("continuous_autonomy", {})
        if not isinstance(section, dict):
            section = {}
            raw["continuous_autonomy"] = section
        section["enabled"] = enabled
        config_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            config_path.write_text(
                yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, default_flow_style=False),
                encoding="utf-8",
            )
            refreshed = load_config(config_path).continuous_autonomy
            _continuous.reload_config(refreshed)
        except (ConfigError, OSError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if not enabled:
            result = _continuous.stop()
            result["config_enabled"] = False
            return result

        try:
            result = _continuous.start()
        except ValueError as exc:
            # Habilitar a configuração é útil mesmo antes de cadastrar o
            # primeiro alvo; o painel mostra o aviso e permite tentar iniciar
            # novamente assim que um alvo for habilitado.
            result = _continuous.status()
            result["warning"] = str(exc)
        result["config_enabled"] = True
        return result

    @router.post("/autonomy/targets/{target_id}/enabled")
    def autonomy_set_target_enabled(target_id: str, body: dict = Body(...)):
        import yaml

        from .config_admin import _read_raw_yaml
        from .config_loader import load_config

        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=422, detail="enabled deve ser booleano")
        raw = _read_raw_yaml(get_config_path())
        section = raw.get("continuous_autonomy", {}) if isinstance(raw, dict) else {}
        targets = section.get("targets", []) if isinstance(section, dict) else []
        target = next((item for item in targets if isinstance(item, dict) and item.get("id") == target_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"Alvo '{target_id}' não encontrado")
        target["enabled"] = enabled
        config_path = Path(get_config_path())
        config_path.write_text(
            yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, default_flow_style=False),
            encoding="utf-8",
        )
        try:
            refreshed = load_config(config_path).continuous_autonomy
            _continuous.reload_config(refreshed)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"target": target, "enabled": enabled}

    @router.post("/autonomy/targets/{target_id}/auto-recover")
    def autonomy_set_target_auto_recover(target_id: str, body: dict = Body(...)):
        import yaml

        from .config_admin import _read_raw_yaml
        from .config_loader import load_config

        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=422, detail="enabled deve ser booleano")
        raw = _read_raw_yaml(get_config_path())
        section = raw.get("continuous_autonomy", {}) if isinstance(raw, dict) else {}
        targets = section.get("targets", []) if isinstance(section, dict) else []
        target = next((item for item in targets if isinstance(item, dict) and item.get("id") == target_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"Alvo '{target_id}' não encontrado")
        target_type = target.get("type", "http_health")
        if target_type == "http_health":
            raise HTTPException(status_code=422, detail="alvos HTTP não possuem autocorreção")
        target["auto_recover"] = enabled
        target["recovery_action"] = (
            "docker_recover" if target_type == "docker_container" else "process_restart"
        )
        config_path = Path(get_config_path())
        config_path.write_text(
            yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, default_flow_style=False),
            encoding="utf-8",
        )
        try:
            refreshed = load_config(config_path).continuous_autonomy
            _continuous.reload_config(refreshed)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"target": target, "auto_recover": enabled}

    @router.delete("/autonomy/targets/{target_id}")
    def autonomy_delete_target(target_id: str):
        import yaml

        from .config_admin import _read_raw_yaml
        from .config_loader import load_config

        raw = _read_raw_yaml(get_config_path())
        section = raw.get("continuous_autonomy", {}) if isinstance(raw, dict) else {}
        targets = section.get("targets", []) if isinstance(section, dict) else []
        if not isinstance(targets, list):
            raise HTTPException(status_code=404, detail=f"Alvo '{target_id}' não encontrado")
        kept = [
            item for item in targets
            if not (isinstance(item, dict) and item.get("id") == target_id)
        ]
        if len(kept) == len(targets):
            raise HTTPException(status_code=404, detail=f"Alvo '{target_id}' não encontrado")
        section["targets"] = kept
        config_path = Path(get_config_path())
        config_path.write_text(
            yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, default_flow_style=False),
            encoding="utf-8",
        )
        try:
            refreshed = load_config(config_path).continuous_autonomy
            _continuous.reload_config(refreshed)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"removed": target_id, "configured_targets": len(refreshed.targets)}

    @router.post("/autonomy/start")
    def autonomy_start(body: dict = Body(default={} )):
        target_ids = body.get("target_ids") if isinstance(body, dict) else None
        if target_ids is not None and not isinstance(target_ids, list):
            raise HTTPException(status_code=422, detail="target_ids deve ser uma lista")
        try:
            return _continuous.start(target_ids=target_ids)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/autonomy/stop")
    def autonomy_stop():
        return _continuous.stop()

    @router.post("/autonomy/alerts")
    def autonomy_alerts(body: dict = Body(default={} )):
        try:
            return _continuous.set_alerts(
                voice_enabled=body.get("voice_enabled"),
                alert_level=body.get("alert_level"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/autonomy/incidents")
    def autonomy_incidents(limit: int = Query(50, ge=1, le=500)):
        return {"incidents": _continuous.status()["incidents"][-limit:]}

    @router.get("/autonomy/recommendations")
    def autonomy_recommendations(limit: int = Query(50, ge=1, le=500)):
        return {"recommendations": _continuous.status()["recommendations"][-limit:]}

    @router.get("/autonomy/delegations")
    def autonomy_delegations(limit: int = Query(50, ge=1, le=500)):
        return {"delegations": _continuous.status()["delegations"][-limit:]}

    @router.post("/autonomy/delegate")
    def autonomy_delegate(body: dict = Body(...)):
        kind = str(body.get("kind", "application")).strip()
        message = str(body.get("message", "")).strip()
        project_id = body.get("project_id")
        if kind not in {"application", "bauer_improvement"}:
            raise HTTPException(status_code=422, detail="kind deve ser application ou bauer_improvement")
        if not message:
            raise HTTPException(status_code=422, detail="message é obrigatório")
        if start_loop is None:
            raise HTTPException(status_code=503, detail="delegação não disponível neste servidor")
        from .continuous_autonomy import DelegationRecord, create_worktree_for_delegation
        from .core.policy import ApprovalManager

        delegation_id = f"delegation-{uuid4()}"
        try:
            isolated, branch = create_worktree_for_delegation(get_workspace(), delegation_id)
            prefix = (
                "Você está trabalhando em workspace isolado e branch temporária. "
                "Não faça deploy, publicação, exclusão ou merge; entregue alterações para revisão humana.\n\n"
            )
            started = start_loop(prefix + message, project_id, isolated)
            run_id = str(started.get("run_id", delegation_id))
            record = DelegationRecord(
                id=delegation_id, kind=kind, message=message, run_id=run_id,
                workspace=str(isolated), branch=branch,
            )
            _continuous.record_delegation(record)
            approval = ApprovalManager(root=_runtime_root).request(
                operation="autonomy.merge_worktree", tool_name="git_worktree",
                reason="Revisar e integrar alterações da delegação autônoma.",
                risk_level="medium", payload={"branch": branch, "workspace": str(isolated), "kind": kind},
                run_id=run_id,
            )
            return {"delegation": asdict(record), "approval": asdict(approval)}
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get("/obs/budget")
    def obs_budget():
        from .core.runtime.autonomy import BudgetManager

        return BudgetManager(root=_runtime_root).status()

    @router.put("/obs/budget")
    def update_obs_budget(payload: Any = Body(...)):
        """Update only the daily cap in the same profile consumed by the Kernel."""
        import math
        from .core.runtime.autonomy import BudgetManager

        if not isinstance(payload, dict) or set(payload) != {"daily_budget_usd"}:
            raise HTTPException(status_code=422, detail="Envie somente o campo obrigatório daily_budget_usd.")
        value = payload["daily_budget_usd"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise HTTPException(status_code=422, detail="daily_budget_usd deve ser um número finito não negativo.")
        try:
            valid = math.isfinite(value) and value >= 0
        except OverflowError:
            valid = False
        if not valid:
            raise HTTPException(status_code=422, detail="daily_budget_usd deve ser um número finito não negativo.")
        budget = BudgetManager(root=_runtime_root)
        budget.set_profile(daily_budget_usd=float(value))
        return budget.status()

    # -- Auditoria e governanca (Fase 11) ---------------------------------
    @router.get("/audit/report")
    def phase11_audit_report(last: str = Query("24h", description="24h | 7d | 2w | 30d")):
        from dataclasses import asdict
        from datetime import datetime, timedelta
        import re
        from .core.audit import build_report

        match = re.fullmatch(r"(\d+)([mhdw])", last.strip().lower())
        if not match:
            raise HTTPException(status_code=400, detail="Use janela como 24h, 7d ou 2w.")
        amount, unit = int(match.group(1)), match.group(2)
        delta = {
            "m": timedelta(minutes=amount), "h": timedelta(hours=amount),
            "d": timedelta(days=amount), "w": timedelta(weeks=amount),
        }[unit]
        return asdict(build_report(_runtime_root, since=datetime.now() - delta, window_label=last))

    @router.get("/audit/runs/{run_id}")
    def phase11_audit_run(run_id: str):
        from dataclasses import asdict
        from .core.audit import audit_run

        audited = audit_run(_runtime_root, run_id, include_events=True, include_tools=True)
        if audited is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' nao encontrada.")
        return asdict(audited)

    @router.get("/audit/runs/{run_id}/score")
    def phase11_audit_score(run_id: str):
        from dataclasses import asdict
        from .core.audit import score_run_by_id

        score = score_run_by_id(_runtime_root, run_id)
        if score is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' nao encontrada.")
        return asdict(score)

    @router.get("/audit/skills")
    @router.get("/audit/skills/insights")
    def phase11_skill_insights(last: str = Query("7d", description="24h | 7d | 2w | 30d")):
        from dataclasses import asdict
        from datetime import datetime, timedelta
        import re
        from .core.audit import build_skill_insights

        match = re.fullmatch(r"(\d+)([mhdw])", last.strip().lower())
        if not match:
            raise HTTPException(status_code=400, detail="Use janela como 24h, 7d ou 2w.")
        amount, unit = int(match.group(1)), match.group(2)
        delta = {
            "m": timedelta(minutes=amount), "h": timedelta(hours=amount),
            "d": timedelta(days=amount), "w": timedelta(weeks=amount),
        }[unit]
        return asdict(build_skill_insights(
            _runtime_root,
            since=datetime.now() - delta,
            window_label=last,
            suggest_new=True,
        ))

    @router.post("/os/command")
    def os_command(body: dict = Body(...)):
        from dataclasses import asdict

        from .core.events import EventBus
        from .core.policy import ApprovalManager, PolicyEngine
        from .core.runtime.run_manager import RunManager
        from .core.runtime.session_manager import SessionManager

        text = str(body.get("text") or body.get("command") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="Campo 'text' obrigatorio.")

        normalized = text.casefold()
        event_bus = EventBus(root=_runtime_root)

        # Atalhos de navegação só valem para comandos curtos ("mostrar runs").
        # Frases longas ("abre o navegador e pesquisa docs do agno") carregam
        # intenção composta e devem chegar ao roteador de intenção lá embaixo.
        is_short = len(normalized.split()) <= 4

        def navigation(path: str, label: str) -> dict[str, Any]:
            return {
                "kind": "navigate",
                "label": label,
                "path": path,
                "message": f"Abrindo {label}.",
            }

        if is_short and any(term in normalized for term in ("ver runs", "mostrar runs", "listar runs", "runs")):
            return navigation("/runs", "Runs")
        if is_short and any(term in normalized for term in ("aprovar", "aprovacao", "aprova", "pendente")):
            return navigation("/approvals", "Approvals")
        if is_short and any(term in normalized for term in ("skill", "capability", "capabilities")):
            return navigation("/skills", "Skills")
        if any(term in normalized for term in ("pausar agente", "pausar agent", "pause agent", "pause agente")):
            agent_id = "default"
            for marker in ("pausar agente", "pausar agent", "pause agent", "pause agente"):
                if marker in normalized:
                    tail = text[normalized.index(marker) + len(marker):].strip()
                    if tail:
                        agent_id = tail.split()[0].strip(".,:;") or agent_id
                    break
            event_bus.publish(
                "tool.call.requested",
                agent_id=agent_id,
                tool_name="bauer_os.pause_agent",
                status="requested",
                message=f"Pause requested for agent {agent_id}",
                data={"source": "bauer_os_lite", "command": text},
            )
            return {
                "kind": "agent_pause_requested",
                "label": f"Agent {agent_id}",
                "path": "/agents",
                "agent_id": agent_id,
                "message": f"Pausa registrada para agent {agent_id}.",
            }
        if is_short and any(term in normalized for term in ("agent", "agente")) and not any(term in normalized for term in ("rodar", "executar")):
            return navigation("/agents", "Agents")
        if is_short and any(term in normalized for term in ("runtime", "agno", "worker")):
            return navigation("/runtime", "Runtime")
        if is_short and any(term in normalized for term in ("arquivo", "workspace", "pesquisar arquivo")):
            return navigation("/projects", "Workspace")
        if is_short and any(term in normalized for term in ("abrir navegador", "navegador", "browser")):
            return {
                "kind": "open_external",
                "label": "Navegador",
                "url": "about:blank",
                "message": "Abrindo o navegador.",
            }

        if any(term in normalized for term in ("painel de controle", "control panel")):
            decision = PolicyEngine(workspace=get_workspace(), runtime_root=_runtime_root).evaluate(
                "os.ui_control",
                {"command": text, "source": "bauer_os_lite"},
            )
            event_bus.publish(
                "policy.evaluated",
                status=decision.action,
                message=decision.reason,
                data={"operation": "os.ui_control", "risk_level": decision.risk_level, "matched_rules": decision.matched_rules},
            )
            if decision.action == "deny":
                return {
                    "kind": "denied",
                    "label": "Painel de controle",
                    "message": decision.reason,
                    "policy": asdict(decision),
                }
            if decision.action == "ask":
                approval = ApprovalManager(root=_runtime_root, event_bus=event_bus).request(
                    operation="os.ui_control",
                    tool_name="bauer_os.open_control_panel",
                    reason=decision.reason,
                    risk_level=decision.risk_level,
                    payload={"command": text, "target": "control_panel"},
                )
                return {
                    "kind": "approval_required",
                    "label": "Painel de controle",
                    "approval": asdict(approval),
                    "policy": asdict(decision),
                    "message": "Acao sensivel enviada para aprovacao.",
                }
            return {
                "kind": "open_external",
                "label": "Painel de controle",
                "url": "ms-settings:",
                "message": "Abrindo painel de controle.",
                "policy": asdict(decision),
            }

        wants_agent_run = any(term in normalized for term in ("rodar agent", "rodar agente", "executar agent", "executar agente"))
        if wants_agent_run:
            agent_id = "default"
            for marker in ("rodar agent", "rodar agente", "executar agent", "executar agente"):
                if marker in normalized:
                    tail = text[normalized.index(marker) + len(marker):].strip()
                    if tail:
                        agent_id = tail.split()[0].strip(".,:;") or agent_id
                    break
            session = SessionManager(root=_runtime_root).create_session(
                user_id="desktop",
                agent_id=agent_id,
                state={"source": "bauer_os_lite", "command": text},
            )
            run = RunManager(root=_runtime_root, event_bus=event_bus).create_run(
                session_id=session.id,
                agent_id=agent_id,
                runtime_adapter="agno",
                input={"message": text, "source": "bauer_os_lite"},
                status="queued",
            )
            return {
                "kind": "run_created",
                "label": f"Agent {agent_id}",
                "path": "/runs",
                "run": asdict(run),
                "session": asdict(session),
                "message": f"Run criada para agent {agent_id}.",
            }

        # Sem atalho determinístico → roteador de intenção (LLM auxiliar).
        # O SkillExecutor cuida de policy → approval → execução → eventos;
        # aqui só interpretamos a intenção e mapeamos o resultado pro palette.
        intent = None
        manifest = None
        try:
            from .core.skills import SkillExecutor, SkillRegistry
            from .os_intent import route_intent

            registry = SkillRegistry()
            intent = route_intent(text, registry.list())
            if intent is not None:
                manifest = registry.get(intent.skill_id)
        except Exception as exc:  # noqa: BLE001 — intent é best-effort.
            logger.debug("os command intent routing failed: %s", exc)
            intent = None
        if intent is not None and manifest is not None:
            result = SkillExecutor(
                workspace=get_workspace(),
                runtime_root=_runtime_root,
                event_bus=event_bus,
            ).execute(manifest, intent.inputs)
            if result.status == "completed":
                return {
                    "kind": "skill_executed",
                    "label": manifest.name,
                    "skill_id": manifest.id,
                    "output": result.output,
                    "message": intent.reason or f"{manifest.name} executada.",
                }
            if result.status == "waiting_approval":
                return {
                    "kind": "approval_required",
                    "label": manifest.name,
                    "approval": result.output.get("approval"),
                    "policy": result.output.get("decision"),
                    "message": "Acao sensivel enviada para aprovacao.",
                }
            if result.status == "denied":
                decision_data = result.output.get("decision") or {}
                return {
                    "kind": "denied",
                    "label": manifest.name,
                    "message": decision_data.get("reason") or "Acao negada pela policy.",
                    "policy": decision_data,
                }
            return {
                "kind": "skill_failed",
                "label": manifest.name,
                "skill_id": manifest.id,
                "message": str(result.output.get("error") or "Falha ao executar a skill."),
            }

        return {
            "kind": "unknown",
            "label": "Bauer Command",
            "message": "Nao reconheci esse comando ainda.",
            "suggestions": [
                "mostrar runs",
                "aprovar acao pendente",
                "rodar agent code",
                "abrir navegador",
                "abrir painel de controle",
                "pesquisar arquivo",
            ],
        }

    @router.get("/os/home")
    def os_home():
        """Painel unificado do Bauer OS: agentes ativos, aprovacoes pendentes,
        tarefas agendadas com falha, budget do dia e ultimas execucoes.

        Cada fonte e isolada em try/except: uma fonte indisponivel degrada o
        cartao correspondente sem derrubar o painel inteiro.
        """
        from dataclasses import asdict

        home: Dict[str, Any] = {}

        # Runs: ativos (nao-terminais) + ultimas execucoes.
        active_agents = 0
        recent_runs: List[Dict[str, Any]] = []
        try:
            from .core.runtime.run_manager import TERMINAL_RUN_STATUSES, RunManager

            runs = RunManager(root=_runtime_root).list_runs()
            active_agents = sum(1 for r in runs if r.status not in TERMINAL_RUN_STATUSES)
            recent_runs = [
                {
                    "id": r.id,
                    "agent_id": r.agent_id,
                    "status": r.status,
                    "runtime_adapter": getattr(r, "runtime_adapter", ""),
                    "started_at": getattr(r, "started_at", ""),
                    "updated_at": getattr(r, "updated_at", ""),
                }
                for r in runs[-6:][::-1]
            ]
        except Exception as exc:  # noqa: BLE001
            logger.debug("os home runs load failed: %s", exc)

        # Aprovacoes pendentes.
        pending_approvals: List[Dict[str, Any]] = []
        try:
            from .core.policy import ApprovalManager

            pending_approvals = [
                asdict(record)
                for record in ApprovalManager(root=_runtime_root).list(status="pending")
            ]
        except Exception as exc:  # noqa: BLE001
            logger.debug("os home approvals load failed: %s", exc)

        # Tarefas agendadas com falha na ultima execucao.
        failed_scheduled: List[Dict[str, Any]] = []
        try:
            from .core.runtime.scheduler import Scheduler

            for task in Scheduler(root=_runtime_root).list_tasks():
                if task.last_error:
                    failed_scheduled.append({
                        "id": task.id,
                        "name": getattr(task, "name", task.id),
                        "last_error": task.last_error,
                        "last_run_id": task.last_run_id,
                        "next_run_at": task.next_run_at,
                    })
        except Exception as exc:  # noqa: BLE001
            logger.debug("os home scheduler load failed: %s", exc)
        if scheduled_tasks is not None:
            for item in scheduled_tasks.list(runs=1)["tasks"]:
                last = item["runs"][0] if item["runs"] else {}
                if last.get("status") == "failed":
                    failed_scheduled.append({
                        "id": item["id"], "name": item["name"], "last_error": last["error"],
                        "last_run_id": last["run_id"], "next_run_at": item["next_run_at"]})

        # Budget do dia: limite/uso vem do autonomy profile; custo do dia do ledger.
        budget: Dict[str, Any] = {}
        try:
            from .core.runtime.autonomy import BudgetManager

            daily = BudgetManager(root=_runtime_root).status().get("daily", {})
            budget = {
                "used_usd": daily.get("used_usd"),
                "limit_usd": daily.get("limit_usd"),
                "remaining_usd": daily.get("remaining_usd"),
                "exceeded": daily.get("exceeded"),
            }
        except Exception as exc:  # noqa: BLE001
            logger.debug("os home budget load failed: %s", exc)
        try:
            summary = cost_summary(_cost_file)
            budget["cost_today_usd"] = summary.get("cost_today_usd")
            budget["calls_today"] = summary.get("calls_today")
        except Exception as exc:  # noqa: BLE001
            logger.debug("os home cost summary failed: %s", exc)

        home["active_agents"] = active_agents
        home["pending_approvals_count"] = len(pending_approvals)
        home["pending_approvals"] = pending_approvals[:5]
        home["failed_scheduled_count"] = len(failed_scheduled)
        home["failed_scheduled"] = failed_scheduled[:5]
        home["budget"] = budget
        home["recent_runs"] = recent_runs
        return home

    @router.get("/runtime/dashboard")
    def runtime_dashboard():
        from .core.runtime.adapters import list_runtime_adapters
        from .core.runtime.resilience import RuntimeControl, WorkerRegistry

        default_adapter = "agno"
        configured: Dict[str, Any] = {}
        try:
            from .config_loader import load_config

            cfg = load_config(get_config_path())
            runtime = getattr(cfg, "runtime", None)
            default_adapter = getattr(runtime, "default_adapter", default_adapter)
            configured = getattr(runtime, "adapters", {}) or {}
        except Exception as exc:  # noqa: BLE001
            logger.debug("runtime dashboard config load failed: %s", exc)

        registered = list_runtime_adapters()
        adapters: List[Dict[str, Any]] = []
        for name in sorted(set(registered) | set(configured)):
            cfg = configured.get(name, {}) if isinstance(configured, dict) else {}
            adapters.append({
                "name": name,
                "registered": name in registered,
                "enabled": bool(cfg.get("enabled", name == "agno")) if isinstance(cfg, dict) else name == "agno",
                "default": name == default_adapter,
                "mode": cfg.get("mode", "sdk" if name == "agno" else "local") if isinstance(cfg, dict) else "-",
                "base_url": cfg.get("base_url", "") if isinstance(cfg, dict) else "",
            })

        return {
            "default_adapter": default_adapter,
            "runtime_mode": "agno",
            "adapters": adapters,
            "workers": WorkerRegistry(root=_runtime_root).list(),
            "kill_switch": RuntimeControl(root=_runtime_root).kill_switch_enabled(),
        }

    @router.get("/runtime/mode")
    def runtime_mode_get():
        return {"runtime_mode": "agno"}

    @router.get("/agents")
    def agents_dashboard():
        agents: List[Dict[str, Any]] = []
        try:
            from .agent_registry import AgentRegistry, list_builtin_specialists

            agents.extend({**agent.to_dict(), "source": "agents.yaml"} for agent in AgentRegistry(Path("agents.yaml")).list_agents())
            agents.extend({**agent.to_dict(), "source": "builtin"} for agent in list_builtin_specialists())
            from .core.runtime.agent_registry import RuntimeAgentRegistry

            agents.extend({**agent.to_dict(), "source": "runtime"} for agent in RuntimeAgentRegistry().list())
        except Exception as exc:  # noqa: BLE001
            logger.debug("agents dashboard load failed: %s", exc)
        seen: Dict[str, Dict[str, Any]] = {}
        public_fields = ("id", "name", "description", "tools", "capabilities", "provider", "model", "source")
        for agent in agents:
            key = str(agent.get("id") or agent.get("name") or "")
            public_agent = {field: agent[field] for field in public_fields if field in agent}
            if "id" not in public_agent:
                public_agent["id"] = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")
            seen.setdefault(key, public_agent)
        from .model_selection import agent_models, chat_auto, chat_selection

        choices, chat, options = agent_models(_runtime_root), chat_selection(_runtime_root), []
        auto = False
        try:
            from .config_loader import load_config
            from .model_router import profiles_from_config

            section = load_config(get_config_path())
            profiles = profiles_from_config(section)
            options = [(p.provider, p.model) for p in profiles.values()]
            auto = bool(section.model.router_enabled and profiles) and chat_auto(_runtime_root) is not False
            chat = chat or (section.model.provider, section.model.name)
            options += [chat, *((f.provider, f.name) for f in section.model.fallback_models),
                        (section.model.provider, section.model.name)]
        except Exception as exc:  # noqa: BLE001
            logger.debug("agent model options unavailable: %s", type(exc).__name__)
        for key, item in seen.items():
            chosen = choices.get(key)
            if chosen:
                item["model_choice"] = {"provider": chosen[0], "model": chosen[1]}
            if str(item.get("model") or "auto") == "auto" or chosen:
                item["provider"], item["model"] = chosen or chat or ("", "")
        return {
            "agents": sorted(seen.values(), key=lambda item: str(item.get("name", ""))),
            "auto": auto,
            "model_options": [{"provider": p, "model": m} for p, m in dict.fromkeys(options) if p and m],
        }

    @router.put("/agents/{agent_id}/model")
    def agent_model_set(agent_id: str, body: dict = Body(...)):
        """Fixa o modelo de um agente; provider e modelo vazios voltam ao automático."""
        from .config_loader import load_config
        from .model_router import local_only_active, provider_e_local
        from .model_selection import credential_missing, set_agent_model

        if agent_id not in {str(a.get("id") or a.get("name") or "") for a in agents_dashboard()["agents"]}:
            raise HTTPException(status_code=404, detail=f"Agente '{agent_id}' não encontrado.")
        provider, model = str(body.get("provider") or "").strip().lower(), str(body.get("model") or "").strip()
        if provider:
            config = load_config(get_config_path())
            if local_only_active() and not provider_e_local(provider, config):
                raise HTTPException(status_code=409, detail="--local ativo: escolha um modelo desta máquina.")
            if credential_missing(provider, config):
                raise HTTPException(status_code=400, detail=f"Falta a chave ou o login de '{provider}'.")
        try:
            set_agent_model(_runtime_root, agent_id, provider, model)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"agent_id": agent_id, "provider": provider, "model": model}

    if scheduled_tasks is not None:
        from .scheduled_tasks import ScheduledTaskError

        def _scheduled(action: Callable[[], Any]) -> Any:
            try:
                return action()
            except ScheduledTaskError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        @router.get("/scheduled-tasks")
        def scheduled_tasks_list():
            return scheduled_tasks.list(runs=10)

        @router.post("/scheduled-tasks")
        def scheduled_tasks_create(body: dict = Body(...)):
            fields = {key: str(body.get(key) or "") for key in ("name", "prompt", "schedule", "project")}
            return _scheduled(lambda: scheduled_tasks.create(**fields, tz=str(body.get("timezone") or "")))

        @router.post("/scheduled-tasks/{task_id}/{action}")
        def scheduled_tasks_action(task_id: str, action: str):
            actions = {"pause": scheduled_tasks.pause, "resume": scheduled_tasks.resume, "run": scheduled_tasks.run_now}
            if action not in actions:
                raise HTTPException(status_code=404, detail="Ação desconhecida.")
            return _scheduled(lambda: actions[action](task_id))

        @router.delete("/scheduled-tasks/{task_id}")
        def scheduled_tasks_delete(task_id: str):
            _scheduled(lambda: scheduled_tasks.delete(task_id))
            return {"deleted": task_id}

    @router.get("/agno/catalog")
    def agno_capability_catalog(agent_id: Optional[str] = Query(None)):
        """Lista capabilities registradas e famílias do SDK sem importar toolkits."""
        from .core.runtime.agno_catalog import AgnoCapabilityCatalog

        agent_tools: list[str] = []
        if agent_id:
            from .core.runtime.agent_registry import RuntimeAgentRegistry

            spec = RuntimeAgentRegistry().get(agent_id)
            if spec is None:
                raise HTTPException(status_code=404, detail=f"Agente '{agent_id}' não encontrado.")
            agent_tools = list(spec.tools)
        return {
            "agent_id": agent_id,
            "capabilities": AgnoCapabilityCatalog().list(agent_tools=agent_tools),
        }

    @router.get("/skills")
    def skills_dashboard():
        from .core.skills import SkillRegistry

        return {"skills": [manifest.to_dict() for manifest in SkillRegistry().list()]}

    @router.post("/approvals/{approval_id}/approve")
    def approve_policy_request(approval_id: str, body: dict | None = Body(default=None)):
        from dataclasses import asdict

        from .core.events import EventBus
        from .agno_runtime import Governance
        from .core.policy import ApprovalManager
        from .core.runtime.run_manager import RunManager

        scope = (body or {}).get("scope", "once")
        if scope not in ("once", "run", "always") or set(body or {}) - {"scope"}:
            raise HTTPException(status_code=422, detail="Escopo deve ser once ou run.")
        try:
            bus = EventBus(root=_runtime_root)
            result = Governance(
                runs=RunManager(root=_runtime_root, event_bus=bus), bus=bus,
                approvals=ApprovalManager(root=_runtime_root, event_bus=bus),
            ).approve(approval_id, scope=scope)
            # The Kernel has already committed fail-closed expiry for an
            # expired Telegram approval. Translate its terminal result to an
            # HTTP conflict after the transaction, so the persisted expiry
            # and failed run are not rolled back.
            result_status = (
                result.get("status") if isinstance(result, dict)
                else getattr(result, "status", None)
            )
            if result_status == "failed":
                raise HTTPException(
                    status_code=409,
                    detail="A aprovação expirou ou a execução foi encerrada.",
                )
            return asdict(result) if hasattr(result, "__dataclass_fields__") else result
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Approval '{approval_id}' nao encontrado.")
        except ValueError:
            raise HTTPException(status_code=409, detail="A aprovação não pode ser aplicada ao estado ou escopo atual.")

    @router.post("/approvals/{approval_id}/deny")
    def deny_policy_request(approval_id: str):
        from .core.events import EventBus
        from .agno_runtime import Governance
        from .core.policy import ApprovalManager
        from .core.runtime.run_manager import RunManager

        try:
            bus = EventBus(root=_runtime_root)
            return Governance(
                runs=RunManager(root=_runtime_root, event_bus=bus), bus=bus,
                approvals=ApprovalManager(root=_runtime_root, event_bus=bus),
            ).deny(approval_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Approval '{approval_id}' nao encontrado.")
        except ValueError:
            raise HTTPException(status_code=409, detail="A aprovação já foi resolvida ou a execução terminou.")

    # ── Config ────────────────────────────────────────────────────────────
    from . import config_admin as ca
    from . import config_profiles as cp

    @router.get("/config")
    def get_config():
        raw = ca._read_raw_yaml(get_config_path())
        return {"config": _mask_secrets(raw)}

    @router.put("/config")
    def put_config(body: dict = Body(...)):
        key = (body.get("key") or "").strip()
        if not key:
            raise HTTPException(status_code=400, detail="Campo 'key' obrigatório.")
        value = body.get("value", "")
        try:
            # env_path explícito: sem isso, set_config_value grava segredos
            # num ".env" relativo ao cwd do processo em vez do .env ao lado
            # do config.yaml realmente em uso — divergem quando o servidor
            # não foi iniciado a partir do diretório do config.
            dest, path = ca.set_config_value(
                key, str(value), config_path=str(get_config_path()),
                env_path=str(get_config_path().parent / ".env"),
            )
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=f"Chave inválida: {exc}")
        # Já está salvo nesse ponto — a checagem abaixo só avisa, nunca desfaz
        # a escrita. O frontend hoje só renderiza mensagem de erro no catch()
        # do fetch, então um alerta "salvou mas está errado" tem que vir como
        # HTTP de erro para aparecer na tela — não existe canal de "warning".
        problem = _validate_live_secret(key, str(value))
        if problem:
            raise HTTPException(
                status_code=422,
                detail=f"{key} salvo, mas {problem}.",
            )
        return {"saved": key, "dest": dest, "path": str(path)}

    @router.get("/config/profiles")
    def get_profiles():
        return {
            "profiles": cp.list_profiles(get_config_path()),
            "active": cp.get_active_profile(),
        }

    @router.post("/config/profiles/{name}/use")
    def use_profile(name: str):
        cp.set_active_profile(name)
        return {"active": name}

    # ── Provider auth: OpenAI/ChatGPT browser (experimental) ─────────────
    @router.get("/auth/openai/status")
    def openai_auth_status():
        return _openai_auth.status()

    @router.post("/auth/openai/start")
    def openai_auth_start():
        from .openai_browser_auth import OpenAIBrowserAuthBusy

        try:
            return _openai_auth.start()
        except OpenAIBrowserAuthBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - resposta nunca expõe URL/token
            logger.warning("openai browser auth start failed (%s)", type(exc).__name__)
            raise HTTPException(
                status_code=502,
                detail="Não foi possível iniciar o login OpenAI.",
            ) from exc

    @router.post("/auth/openai/logout")
    def openai_auth_logout():
        return {"disconnected": bool(_openai_auth.logout())}

    # ── Logs ──────────────────────────────────────────────────────────────
    @router.get("/logs/{name}/tail")
    def logs_tail(name: str, lines: int = Query(200, ge=1, le=5000)):
        if not _SAFE_LOG_NAME.match(name):
            raise HTTPException(status_code=400, detail="Nome de log inválido.")
        fname = name if name.endswith(".log") else f"{name}.log"
        raw = tail_log(_logs_dir / fname, lines)
        # Logs do gateway carregam tokens de bot em URLs — redige antes de expor à UI.
        try:
            from .secrets_scanner import redact

            scrubbed = [redact(line) for line in raw]
        except Exception:  # noqa: BLE001
            scrubbed = raw
        return {"name": fname, "lines": scrubbed}

    return router
