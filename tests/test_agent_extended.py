"""Testes para bauer/agent.py — funções puras e lógica de turno."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bauer.agent import (
    _build_system_prompt,
    _collect_response,
    _run_orchestrator_inline,
)
from bauer.tool_router import ToolRouter


# ─── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return workspace


@pytest.fixture
def router(ws: Path) -> ToolRouter:
    return ToolRouter(workspace=ws)


def _client(chunks: list[str]) -> MagicMock:
    c = MagicMock()
    c.chat_stream.return_value = iter(chunks)
    return c


# ─── _extract_text_from_pseudo_json ──────────────────────────────────────────


# ─── _try_parse_tool ─────────────────────────────────────────────────────────


# ─── _collect_response ────────────────────────────────────────────────────────


def test_collect_response_joins_chunks():
    client = _client(["Hel", "lo ", "World"])
    result = _collect_response(client, "phi4-mini", [{"role": "user", "content": "oi"}])
    assert result == "Hello World"


def test_collect_response_empty():
    client = _client([])
    result = _collect_response(client, "phi4-mini", [])
    assert result == ""


# ─── _build_system_prompt ────────────────────────────────────────────────────


def test_build_system_prompt_contains_tools(router: ToolRouter):
    prompt = _build_system_prompt(router)
    assert "list_dir" in prompt
    assert "read_file" in prompt
    assert "write_file" in prompt


def test_build_system_prompt_is_string(router: ToolRouter):
    prompt = _build_system_prompt(router)
    assert isinstance(prompt, str)
    assert len(prompt) > 100


# ─── minimal_code_mode (escada de decisão "código mínimo") ─────────────────


def test_agent_section_minimal_code_mode_default_true():
    from bauer.config_loader import AgentSection

    assert AgentSection().minimal_code_mode is True


def test_build_system_prompt_includes_ladder_when_enabled(router: ToolRouter):
    from bauer.config_loader import AgentSection, BauerConfig, ModelSection

    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"), agent=AgentSection(minimal_code_mode=True))
    with patch("bauer.config_loader.load_config", return_value=cfg):
        prompt = _build_system_prompt(router)
    assert "ESCADA DE DECISAO" in prompt


def test_build_system_prompt_excludes_ladder_when_disabled(router: ToolRouter):
    from bauer.config_loader import AgentSection, BauerConfig, ModelSection

    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"), agent=AgentSection(minimal_code_mode=False))
    with patch("bauer.config_loader.load_config", return_value=cfg):
        prompt = _build_system_prompt(router)
    assert "ESCADA DE DECISAO" not in prompt


def test_build_system_prompt_ladder_defaults_true_on_config_load_failure(router: ToolRouter):
    with patch("bauer.config_loader.load_config", side_effect=FileNotFoundError("no config")):
        prompt = _build_system_prompt(router)
    assert "ESCADA DE DECISAO" in prompt


# ─── specialist_delegation (delegate_task a agents especialistas) ──────────


def _write_agents_yaml(tmp_path, agents: list[dict]) -> str:
    import yaml as _yaml
    p = tmp_path / "agents.yaml"
    p.write_text(_yaml.dump({"agents": agents}, allow_unicode=True), encoding="utf-8")
    return str(p)


def test_agent_section_specialist_delegation_default_true():
    from bauer.config_loader import AgentSection

    assert AgentSection().specialist_delegation is True


def test_build_system_prompt_lists_local_specialists_when_enabled(router: ToolRouter, tmp_path, monkeypatch):
    from bauer.config_loader import AgentSection, BauerConfig, ModelSection

    agents_file = _write_agents_yaml(tmp_path, [{
        "name": "devops-specialist",
        "description": "Docker, Kubernetes, CI/CD",
        "system": "Voce e devops.",
    }])
    monkeypatch.setenv("BAUER_AGENTS_FILE", agents_file)
    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"), agent=AgentSection(specialist_delegation=True))
    with patch("bauer.config_loader.load_config", return_value=cfg):
        prompt = _build_system_prompt(router)

    assert "ESPECIALISTAS DISPONIVEIS" in prompt
    assert "devops-specialist" in prompt
    assert "Docker, Kubernetes, CI/CD" in prompt
    assert "delegate_task" in prompt


def test_build_system_prompt_excludes_specialists_when_disabled(router: ToolRouter, tmp_path, monkeypatch):
    from bauer.config_loader import AgentSection, BauerConfig, ModelSection

    agents_file = _write_agents_yaml(tmp_path, [{
        "name": "devops-specialist", "description": "d", "system": "s",
    }])
    monkeypatch.setenv("BAUER_AGENTS_FILE", agents_file)
    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"), agent=AgentSection(specialist_delegation=False))
    with patch("bauer.config_loader.load_config", return_value=cfg):
        prompt = _build_system_prompt(router)

    assert "ESPECIALISTAS DISPONIVEIS" not in prompt
    assert "devops-specialist" not in prompt


def test_build_system_prompt_no_stray_section_when_pool_empty(router: ToolRouter, tmp_path, monkeypatch):
    """Toggle ligado mas sem nenhum especialista (embutido OU do usuário) —
    não deve sobrar seção vazia. Os especialistas embutidos (bauer/data/
    agents/specialists.yaml) SEMPRE existem em produção — mockar
    list_builtin_specialists() é o único jeito de simular o pool
    verdadeiramente vazio."""
    from bauer.config_loader import AgentSection, BauerConfig, ModelSection

    monkeypatch.setenv("BAUER_AGENTS_FILE", str(tmp_path / "nao-existe.yaml"))
    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"), agent=AgentSection(specialist_delegation=True))
    with patch("bauer.config_loader.load_config", return_value=cfg), \
         patch("bauer.agent_registry.list_builtin_specialists", return_value=[]):
        prompt = _build_system_prompt(router)

    assert "ESPECIALISTAS DISPONIVEIS" not in prompt


def test_build_system_prompt_includes_builtin_specialists_with_no_user_file(
    router: ToolRouter, tmp_path, monkeypatch
):
    """Sem nenhum agents.yaml do usuário (BAUER_AGENTS_FILE aponta pra um
    path inexistente): os especialistas EMBUTIDOS ainda aparecem — é
    exatamente o cenário 'bauer agent rodado de qualquer pasta' que motivou
    empacotar os especialistas junto com o Bauer em vez de depender de um
    agents.yaml no cwd/home do usuário."""
    from bauer.config_loader import AgentSection, BauerConfig, ModelSection

    monkeypatch.setenv("BAUER_AGENTS_FILE", str(tmp_path / "nao-existe.yaml"))
    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"), agent=AgentSection(specialist_delegation=True))
    with patch("bauer.config_loader.load_config", return_value=cfg):
        prompt = _build_system_prompt(router)

    assert "ESPECIALISTAS DISPONIVEIS" in prompt
    assert "devops-specialist" in prompt


def test_build_system_prompt_specialists_excludes_remote_agents(router: ToolRouter, tmp_path, monkeypatch):
    """Agents remotos (com url) não entram na lista — não precisam de aviso
    prévio no prompt, isso é decisão de infra do usuário."""
    from bauer.config_loader import AgentSection, BauerConfig, ModelSection

    agents_file = _write_agents_yaml(tmp_path, [{
        "name": "worker-remoto", "description": "remoto", "system": "s",
        "url": "http://localhost:9000",
    }])
    monkeypatch.setenv("BAUER_AGENTS_FILE", agents_file)
    cfg = BauerConfig(model=ModelSection(provider="ollama", name="x"), agent=AgentSection(specialist_delegation=True))
    with patch("bauer.config_loader.load_config", return_value=cfg):
        prompt = _build_system_prompt(router)

    assert "worker-remoto" not in prompt


def test_specialist_delegation_defaults_true_on_config_load_failure(router: ToolRouter, tmp_path, monkeypatch):
    agents_file = _write_agents_yaml(tmp_path, [{
        "name": "devops-specialist", "description": "d", "system": "s",
    }])
    monkeypatch.setenv("BAUER_AGENTS_FILE", agents_file)
    with patch("bauer.config_loader.load_config", side_effect=FileNotFoundError("no config")):
        prompt = _build_system_prompt(router)
    assert "devops-specialist" in prompt


# ─── run_one_turn ─────────────────────────────────────────────────────────────


# ─── run_one_turn_with_fallback ───────────────────────────────────────────────


# ─── _run_orchestrator_inline ────────────────────────────────────────────────


def _make_orchestrator(plan_steps=None, execute_results=None, synthesize_result="Síntese final"):
    orch = MagicMock()
    steps = plan_steps or [
        {"id": 1, "goal": "passo 1", "tools": False, "depends_on": [], "agent": ""},
    ]
    orch.plan.return_value = steps
    orch._topological_batches.return_value = [[s] for s in steps]

    from bauer.orchestrator import StepResult
    results = execute_results or [
        StepResult(id=1, goal="passo 1", model_used="phi4-mini", response="resultado 1"),
    ]
    orch.execute_parallel_steps.return_value = results
    orch.synthesize.return_value = synthesize_result
    return orch


def test_run_orchestrator_inline_success():
    from rich.console import Console
    console = Console(quiet=True)
    orch = _make_orchestrator(synthesize_result="Resposta orquestrada.")

    result = _run_orchestrator_inline("tarefa complexa", orch, console)
    assert result == "Resposta orquestrada."


def test_run_orchestrator_inline_plan_error():
    """Erro no planejamento retorna string vazia."""
    from rich.console import Console
    console = Console(quiet=True)

    orch = MagicMock()
    orch.plan.side_effect = RuntimeError("planejador offline")

    result = _run_orchestrator_inline("tarefa", orch, console)
    assert result == ""


def test_run_orchestrator_inline_empty_steps():
    """Sem passos retorna string vazia."""
    from rich.console import Console
    console = Console(quiet=True)

    orch = MagicMock()
    orch.plan.return_value = []
    orch._topological_batches.return_value = []

    result = _run_orchestrator_inline("tarefa", orch, console)
    assert result == ""


def test_run_orchestrator_inline_with_tool_log():
    """Passos com tool_log exibem ferramentas usadas."""
    from bauer.orchestrator import StepResult
    from rich.console import Console

    console = Console(quiet=True)
    orch = _make_orchestrator(
        execute_results=[
            StepResult(
                id=1, goal="g", model_used="m", response="r",
                tool_log=[{"tool": "list_dir", "result": "ok"}]
            )
        ],
        synthesize_result="ok",
    )
    result = _run_orchestrator_inline("tarefa", orch, console)
    assert result == "ok"


def test_run_orchestrator_inline_execute_error_continues():
    """Erro em execute continua para próxima onda."""
    from rich.console import Console
    from bauer.orchestrator import StepResult

    console = Console(quiet=True)
    orch = MagicMock()
    steps = [
        {"id": 1, "goal": "passo 1", "depends_on": [], "agent": ""},
        {"id": 2, "goal": "passo 2", "depends_on": [], "agent": ""},
    ]
    orch.plan.return_value = steps
    orch._topological_batches.return_value = [[steps[0]], [steps[1]]]
    orch.execute_parallel_steps.side_effect = [
        RuntimeError("falha passo 1"),
        [StepResult(id=2, goal="passo 2", model_used="m", response="ok2")],
    ]
    orch.synthesize.return_value = "sintese parcial"

    result = _run_orchestrator_inline("tarefa", orch, console)
    # Deve continuar e retornar sintese com o que conseguiu
    assert isinstance(result, str)


def test_run_orchestrator_inline_no_results_returns_empty():
    """Se nenhum passo produz resultado, retorna vazio."""
    from rich.console import Console
    console = Console(quiet=True)

    orch = MagicMock()
    orch.plan.return_value = [{"id": 1, "goal": "g", "depends_on": [], "agent": ""}]
    orch._topological_batches.return_value = [[{"id": 1, "goal": "g", "depends_on": [], "agent": ""}]]
    orch.execute_parallel_steps.side_effect = RuntimeError("falhou tudo")

    result = _run_orchestrator_inline("tarefa", orch, console)
    assert result == ""
