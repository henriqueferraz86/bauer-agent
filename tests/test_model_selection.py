"""Modelo automático, por agente e motivo público da falha (sprint 113)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bauer import model_selection as ms
from bauer.config_loader import load_config
from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter
from bauer.server import create_app
from bauer.tool_router import ToolRouter

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

CONFIG = """
model:
  provider: openrouter
  name: base/model
  router_enabled: true
  fallback_models: [{provider: openrouter, name: reserva/model}]
  profiles:
    fast: {provider: openrouter, model: rapido/model}
    heavy: {provider: openrouter, model: forte/model}
"""
HARD = "refatore a arquitetura do runtime para múltiplos backends"


@pytest.fixture
def serve(tmp_path, monkeypatch, modelo_do_cliente):
    monkeypatch.setenv("OPENROUTER_API_KEY", "teste")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("BAUER_HOME", str(tmp_path / "home"))
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG, encoding="utf-8")
    seen: list[str] = []
    client = MagicMock()
    client._provider = "openrouter"
    client.chat_stream.side_effect = lambda model, _payload: seen.append(model) or iter(["ok"])
    (tmp_path / "ws").mkdir()
    root = tmp_path / "runtime"
    with patch("bauer.projects_registry._DEFAULT_REGISTRY", tmp_path / "p.json"):
        app = create_app(
            model_name="base/model", applied_context=4096, router=ToolRouter(workspace=tmp_path / "ws"),
            client=client, system_prompt="s", sessions_dir=tmp_path / "sessions", api_key="",
            rate_limit_requests=0, config_path=config,
        )
        yield SimpleNamespace(http=TestClient(app), seen=seen, root=root, config=config)


def test_manual_choice_turns_automatic_off_and_back_on(serve):
    assert serve.http.get("/status").json()["auto"] is True
    serve.http.get("/stream", params={"message": HARD})
    assert serve.seen[-1] == "forte/model"

    assert serve.http.post("/models/switch", json={"model": "manual/model"}).json()["auto"] is False
    serve.http.get("/stream", params={"message": HARD})
    assert serve.seen[-1] == "manual/model"
    assert ms.chat_auto(serve.root) is False

    assert serve.http.post("/models/switch", json={"auto": True}).json()["auto"] is True
    serve.http.get("/stream", params={"message": HARD})
    assert serve.seen[-1] == "forte/model"
    assert ms.chat_selection(serve.root) == ("openrouter", "manual/model")


def test_agent_choice_wins_over_automatic(serve):
    agents = {a["id"]: a for a in serve.http.get("/api/agents").json()["agents"]}
    assert "code-specialist" in agents and "bauer.dev" in agents
    message = "faça code review e refactor do código com testes"
    from bauer.agent_registry import match_agents, merged_specialist_pool

    matched = match_agents(message, merged_specialist_pool("nenhum.yaml"))
    assert matched is not None
    url = f"/api/agents/{matched.name}/model"
    assert serve.http.put(url, json={"provider": "openrouter", "model": "proprio/model"}).status_code == 200
    serve.http.get("/stream", params={"message": message})
    assert serve.seen[-1] == "proprio/model"
    assert serve.http.put(url, json={}).status_code == 200
    assert ms.agent_models(serve.root) == {}


def test_agent_choice_is_validated(serve):
    put = serve.http.put
    assert put("/api/agents/nao-existe/model", json={}).status_code == 404
    assert put("/api/agents/bauer.dev/model", json={"provider": "openrouter"}).status_code == 400
    missing = put("/api/agents/bauer.dev/model", json={"provider": "anthropic", "model": "claude"})
    assert missing.status_code == 400 and "anthropic" in missing.json()["detail"]
    assert ms.agent_models(serve.root) == {}


def test_switch_without_credential_is_refused_with_the_reason(serve):
    answer = serve.http.post("/models/switch", json={"provider": "anthropic", "model": "claude"})
    assert answer.status_code == 400 and "Falta a chave" in answer.json()["detail"]
    assert serve.http.get("/status").json()["provider"] == "openrouter"


def test_automatic_agent_follows_the_chat_and_not_the_config(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG, encoding="utf-8")
    ms.save_chat_selection(tmp_path, "openai", "gpt-chat", auto=True)
    ms.set_agent_model(tmp_path, "bauer.qa", "openrouter", "qa/model")

    def effective(agent_id, model="auto"):
        adapter = AgnoRuntimeAdapter(config=load_config(config), runtime_policy_root=tmp_path)
        return adapter._effective_model_spec({"id": agent_id, "provider": "openrouter", "model": model})

    assert effective("bauer.dev") == ("openai", "gpt-chat")
    assert effective("bauer.qa") == ("openrouter", "qa/model")
    assert effective("bauer.qa", "explicito/model") == ("openrouter", "explicito/model")


def test_local_mode_ignores_cloud_choices(tmp_path, monkeypatch):
    ms.save_chat_selection(tmp_path, "openai", "gpt-chat", auto=None)
    ms.set_agent_model(tmp_path, "bauer.qa", "openrouter", "qa/model")
    monkeypatch.setattr("bauer.model_router.local_only_active", lambda: True)
    assert ms.selection_for_agent(tmp_path, "bauer.qa") is None


def test_delegated_task_uses_the_turn_model_and_the_agent_choice(tmp_path):
    stale, turn, own = MagicMock(), MagicMock(), MagicMock()
    for item in (stale, turn, own):
        item.chat_stream.side_effect = lambda _model, _messages: iter(["feito"])
    router = ToolRouter(workspace=tmp_path, llm_client=stale, model_name="boot/model")
    chosen = {}
    token = ms.TURN_MODEL.set(ms.TurnModel(turn, "turno/model", chosen.get))
    try:
        router._delegate_task({"task": "revise o código", "agent_name": "code-specialist"})
        assert turn.chat_stream.call_args.args[0] == "turno/model"
        chosen["code-specialist"] = (own, "proprio/model")
        router._delegate_task({"task": "revise o código", "agent_name": "code-specialist"})
        assert own.chat_stream.call_args.args[0] == "proprio/model"
    finally:
        ms.TURN_MODEL.reset(token)
    stale.chat_stream.assert_not_called()


@pytest.mark.parametrize(("status", "expected"), [(401, "credencial"), (429, "limite"), (500, "logs")])
def test_public_failure_reason_never_repeats_the_provider_text(status, expected):
    from bauer.core.runtime.agno_turn import AgnoTurnError

    text = ms.failure_reason(AgnoTurnError("segredo-interno", status_code=status), "openai", "gpt")
    assert expected in text and "segredo" not in text


@pytest.mark.parametrize(("status", "message"), [
    (429, "rate limit"), (400, "HTTP 400: model_not_found, not supported when using Codex"),
])
def test_reserve_takes_over_and_is_shown(serve, monkeypatch, status, message):
    from bauer.core.runtime import agno_turn

    def run(_config, _router, *, model, **_kwargs):
        if model != "reserva/model":
            raise agno_turn.AgnoTurnError(message, status_code=status)
        return "resposta da reserva", []

    monkeypatch.setattr(agno_turn, "_executa", run)
    text = serve.http.get("/stream", params={"message": "oi, tudo bem?"}).text
    assert "resposta da reserva" in text
    assert '"tier": "reserva"' in text and '"model": "reserva/model"' in text


def test_damaged_files_mean_no_choice(tmp_path):
    (tmp_path / ms.STATE_FILE).write_text("{", encoding="utf-8")
    (tmp_path / ms.AGENTS_FILE).write_text('{"a": 1, "b": {"provider": "x"}}', encoding="utf-8")
    assert ms.chat_selection(tmp_path) is None and ms.agent_models(tmp_path) == {}
    with pytest.raises(ValueError):
        ms.set_agent_model(tmp_path, "a", "../x", "m")
