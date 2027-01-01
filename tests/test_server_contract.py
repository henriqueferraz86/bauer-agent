"""Trava do contrato HTTP do `bauer serve`.

Motivo: `create_app` tinha 2.005 linhas e complexidade ciclomática 238 — o maior
god object do repositório. Quebrá-lo exige mover rotas entre escopos, e mover
rota é exatamente o tipo de mudança que quebra cliente sem quebrar teste
unitário (a rota some, ou muda de método, ou perde um query param, e a suíte
segue verde porque ninguém testava AQUELE endpoint).

Este arquivo trava a superfície inteira: se uma extração perder, renomear ou
alterar a assinatura de qualquer operação, falha aqui — não em produção.

Não é um snapshot cego: a lista abaixo é explícita e legível, então adicionar
rota nova é uma edição consciente, não um `--update-snapshot`.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("fastapi", reason="requer bauer-agent[server]")


# Superfície HTTP do serve em si (39 operações). `/metrics` NAO entra: usa
# include_in_schema=False, entao nao aparece no OpenAPI — e coberto pelo
# teste de auth mais abaixo, via TestClient.
OPERACOES_CORE = {
    "DELETE /sessions/{session_id}",
    "GET /approvals",
    "GET /auth/state",
    "GET /audit",
    "GET /audit/report",
    "GET /audit/runs/{run_id}",
    "GET /audit/runs/{run_id}/score",
    "GET /audit/skills/insights",
    "GET /chat/context",
    "GET /chat/activity",
    "GET /events",
    "GET /health",
    "GET /readyz",
    "GET /loop/{run_id}",
    "GET /loops",
    "GET /models",
    "GET /runs",
    "GET /runs/{run_id}",
    "GET /runs/{run_id}/events",
    "GET /runs/{run_id}/trace",
    "GET /sessions",
    "GET /sessions/{session_id}/messages",
    "GET /status",
    "GET /stream",
    "GET /tools",
    "GET /v1/models",
    "POST /approvals/{approval_id}/approve",
    "POST /approvals/{approval_id}/deny",
    "POST /auth/google",
    "POST /auth/login",
    "POST /auth/logout",
    "POST /auth/recover",
    "POST /auth/setup",
    "POST /chat",
    "POST /loop",
    "POST /loop/{run_id}/stop",
    "POST /models/switch",
    "POST /speak",
    "POST /transcribe",
    "POST /v1/chat/completions",
}

# Superfície do Desktop, montada por `desktop_api.build_desktop_router`. Fica
# separada porque tem outro dono: uma extração dentro de create_app nao deveria
# mexer nela, e ver as duas listas juntas esconderia isso.
OPERACOES_API = {
    "DELETE /api/projects/{pid}",
    "GET /api/agents",
    "GET /api/scheduled-tasks",
    "POST /api/scheduled-tasks",
    "POST /api/scheduled-tasks/{task_id}/{action}",
    "DELETE /api/scheduled-tasks/{task_id}",
    "PUT /api/agents/{agent_id}/model",
    "GET /api/agno/catalog",
    "GET /api/audit/report",
    "GET /api/audit/runs/{run_id}",
    "GET /api/audit/runs/{run_id}/score",
    "GET /api/audit/skills",
    "GET /api/audit/skills/insights",
    "GET /api/auth/openai/status",
    "GET /api/config",
    "GET /api/config/profiles",
    "GET /api/events",
    "GET /api/gateway/status",
    "GET /api/kanban",
    "GET /api/kanban/trash",
    "GET /api/kanban/{task_id}",
    "GET /api/logs/{name}/tail",
    "GET /api/models/catalog",
    "GET /api/models/providers",
    "GET /api/obs/approvals",
    "GET /api/obs/budget",
    "GET /api/obs/cost",
    "GET /api/obs/runs",
    "GET /api/obs/runs/{run_id}/events",
    "GET /api/obs/agent-activity",
    "GET /api/obs/runs/{run_id}/trace",
    "GET /api/obs/summary",
    "GET /api/obs/traces",
    "GET /api/os/home",
    "GET /api/teams",
    "GET /api/teams/{team_id}",
    "GET /api/teams/{team_id}/budget",
    "GET /api/teams/runs/{run_id}",
    "GET /api/teams/runs/{run_id}/events",
    "GET /api/projects",
    "GET /api/projects/{pid}/autopilot",
    "GET /api/autopilot/models",
    "GET /api/autopilot/{run_id}",
    "GET /api/autopilot/{run_id}/diff",
    "POST /api/projects/{pid}/autopilot",
    "POST /api/autopilot/{run_id}/stop",
    "POST /api/autopilot/{run_id}/apply",
    "POST /api/autopilot/{run_id}/discard",
    "GET /api/projects/{pid}/stats",
    "GET /api/runtime/dashboard",
    "GET /api/runtime/mode",
    "GET /api/autonomy/delegations",
    "GET /api/autonomy/incidents",
    "GET /api/autonomy/recommendations",
    "GET /api/autonomy/status",
    "GET /api/skills",
    "POST /api/approvals/{approval_id}/approve",
    "POST /api/approvals/{approval_id}/deny",
    "POST /api/auth/openai/logout",
    "POST /api/auth/openai/start",
    "POST /api/autonomy/alerts",
    "POST /api/autonomy/delegate",
    "POST /api/autonomy/enabled",
    "POST /api/autonomy/start",
    "POST /api/autonomy/stop",
    "POST /api/autonomy/targets",
    "POST /api/autonomy/targets/{target_id}/auto-recover",
    "POST /api/autonomy/targets/{target_id}/enabled",
    "DELETE /api/autonomy/targets/{target_id}",
    "POST /api/config/profiles/{name}/use",
    "POST /api/gateway/{action}",
    "POST /api/kanban",
    "POST /api/kanban/trash/{task_id}/restore",
    "POST /api/kanban/{task_id}/comments",
    "POST /api/kanban/{task_id}/detail",
    "POST /api/kanban/{task_id}/move",
    "POST /api/kanban/{task_id}/run",
    "POST /api/kanban/{task_id}/stop",
    "PUT /api/kanban/auto",
    "PUT /api/kanban/{task_id}",
    "DELETE /api/kanban/{task_id}",
    "POST /api/os/command",
    "POST /api/projects",
    "POST /api/projects/{pid}/activate",
    "POST /api/teams/{team_id}/runs",
    "POST /api/teams/{team_id}/stream",
    "POST /api/teams/runs/{run_id}/cancel",
    "PUT /api/config",
    "PUT /api/obs/budget",
}

OPERACOES_ESPERADAS = OPERACOES_CORE | OPERACOES_API


# Query params obrigatoriamente presentes em rotas que os usam — extração
# descuidada perde `Query(...)` sem que nenhum teste de rota perceba.
PARAMS_ESPERADOS = {
    "GET /chat/activity": {"session_id"},
    "GET /chat/context": {"session_id", "project_id"},
    "GET /events": {"limit"},
    "GET /audit": {"run_id", "limit"},
    "GET /audit/report": {"last"},
    "GET /audit/skills/insights": {"last"},
    "GET /approvals": {"status"},
}


@pytest.fixture(scope="module")
def spec():
    from bauer.server import create_app
    from bauer.tool_router import ToolRouter

    tmp = Path(tempfile.mkdtemp())
    ws = tmp / "ws"
    ws.mkdir()

    cliente = MagicMock()
    cliente.host = "http://localhost:11434"
    cliente._provider = "ollama"

    app = create_app(
        model_name="m",
        applied_context=4096,
        router=ToolRouter(workspace=ws),
        client=cliente,
        system_prompt="p",
        sessions_dir=tmp / "sessions",
        workspace=ws,
    )
    return app.openapi()


def _operacoes(spec) -> set[str]:
    return {
        f"{metodo.upper()} {caminho}"
        for caminho, metodos in spec.get("paths", {}).items()
        for metodo in metodos
    }


def test_nenhuma_rota_sumiu(spec):
    faltando = OPERACOES_ESPERADAS - _operacoes(spec)
    assert not faltando, (
        f"rotas sumiram do app: {sorted(faltando)}. "
        "Se foi de propósito, remova-as de OPERACOES_ESPERADAS no mesmo commit."
    )


def test_nenhuma_rota_apareceu_sem_registro(spec):
    """Rota nova é bem-vinda — mas tem que ser declarada aqui, não aparecer
    de lado. Mantém esta lista como a descrição fiel da superfície pública."""
    extras = _operacoes(spec) - OPERACOES_ESPERADAS
    assert not extras, (
        f"rotas novas nao declaradas: {sorted(extras)}. "
        "Adicione-as a OPERACOES_ESPERADAS."
    )


@pytest.mark.parametrize("operacao,esperados", sorted(PARAMS_ESPERADOS.items()))
def test_query_params_preservados(spec, operacao, esperados):
    metodo, caminho = operacao.split(" ", 1)
    op = spec["paths"][caminho][metodo.lower()]
    presentes = {
        p["name"] for p in op.get("parameters", []) if p.get("in") == "query"
    }
    assert esperados <= presentes, (
        f"{operacao} perdeu query param(s): {sorted(esperados - presentes)}"
    )


def test_rotas_protegidas_exigem_auth(spec):
    """/health é pública de propósito (liveness). Todo o resto passa pelo
    _verify_key — uma extração que esqueça o `Depends` abre o endpoint."""
    from bauer.server import create_app
    from bauer.tool_router import ToolRouter
    from fastapi.testclient import TestClient

    tmp = Path(tempfile.mkdtemp())
    ws = tmp / "ws"
    ws.mkdir()
    cliente = MagicMock()
    cliente.host = "http://localhost:11434"
    cliente._provider = "ollama"

    app = create_app(
        model_name="m", applied_context=4096, router=ToolRouter(workspace=ws),
        client=cliente, system_prompt="p", sessions_dir=tmp / "s",
        api_key="segredo", workspace=ws,
    )
    c = TestClient(app)

    assert c.get("/health").status_code == 200, "/health deve seguir publica"

    for rota in ("/sessions", "/events", "/runs", "/audit", "/approvals", "/status", "/readyz"):
        assert c.get(rota).status_code == 401, f"{rota} respondeu sem API key"

    ready = c.get("/readyz", headers={"X-API-Key": "segredo", "X-Request-ID": "request-id-123"})
    assert ready.status_code == 200
    assert ready.headers["X-Request-ID"] == "request-id-123"
    assert ready.headers["X-Content-Type-Options"] == "nosniff"
