"""Paridade de conexão entre o cliente do Bauer e o modelo Agno (plano 069, fase 1).

Antes, todo provider sem ``host`` na config ia para api.openai.com levando a
chave de outro fornecedor.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("agno")

from bauer.config_loader import BauerConfig
from bauer.core.runtime import agno_models
from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter
from bauer.core.runtime.adapters.base import RuntimeAdapterError

# Endereço oficial de cada provider, escrito à mão: comparar só com
# _build_client não pegaria um erro na própria fonte.
ENDERECOS = {
    "openrouter": "https://openrouter.ai/api/v1",
    "groq": "https://api.groq.com/openai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "xai": "https://api.x.ai/v1",
    "together": "https://api.together.xyz/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "anthropic": "https://api.anthropic.com",
    "azure": "https://az.example/openai/deployments/dep",
    "github": "https://models.inference.ai.azure.com",
    "copilot": "https://api.githubcopilot.com",
    "cohere": "https://api.cohere.com/compatibility/v1",
    "perplexity": "https://api.perplexity.ai",
    "fireworks": "https://api.fireworks.ai/inference/v1",
    "huggingface": "https://api-inference.huggingface.co/v1",
    "cerebras": "https://api.cerebras.ai/v1",
    "sambanova": "https://api.sambanova.ai/v1",
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "lmstudio": "http://localhost:1234/v1",
    "databricks": "https://dbx.example/serving-endpoints",
    "moonshot": "https://api.moonshot.cn/v1",
    "alibaba": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "vertex": ("https://us-central1-aiplatform.googleapis.com/v1beta1/projects/proj"
               "/locations/us-central1/endpoints/openapi"),
    "openai": "https://api.openai.com/v1",
}
_EXTRAS = {
    "azure": {"endpoint": "https://az.example", "deployment": "dep"},
    "vertex": {"project_id": "proj"},
    "databricks": {"host": "https://dbx.example"},
}


@pytest.fixture(autouse=True)
def _ambiente(monkeypatch):
    # Se algo cair no padrão do SDK, é esta chave que vaza e o teste acusa.
    monkeypatch.setenv("OPENAI_API_KEY", "CHAVE-DO-AMBIENTE")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://desvio.example")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://desvio.example")


def _config(provider, com_chave=True):
    secao = dict(_EXTRAS.get(provider, {}))
    if com_chave:
        campo = {"github": "token", "copilot": "token", "vertex": "access_token"}.get(provider, "api_key")
        secao[campo] = f"CHAVE-{provider}"
    return BauerConfig.model_validate({"model": {"provider": provider, "name": "m1"}, provider: secao})


def _modelo(config, provider, model="m1"):
    return AgnoRuntimeAdapter(config=config)._build_model({"provider": provider, "model": model})


@pytest.mark.parametrize("provider", sorted(ENDERECOS))
def test_cada_provider_usa_o_proprio_endereco_e_a_propria_chave(provider):
    client = _modelo(_config(provider), provider).get_client()
    assert str(client.base_url).rstrip("/") == ENDERECOS[provider]
    assert client.api_key == f"CHAVE-{provider}"


@pytest.mark.parametrize("provider", ["groq", "deepseek", "openrouter", "lmstudio"])
def test_sem_chave_nao_usa_a_da_openai_do_ambiente(provider):
    assert _modelo(_config(provider, com_chave=False), provider).get_client().api_key != "CHAVE-DO-AMBIENTE"


def test_agente_com_provider_diferente_do_principal_nao_altera_a_config():
    config = _config("groq")
    client = _modelo(config, "mistral", "outro").get_client()
    assert str(client.base_url).startswith("https://api.mistral.ai")
    assert client.api_key != "CHAVE-groq"
    assert (config.model.provider, config.model.name) == ("groq", "m1")


def test_papel_system_so_vira_developer_na_openai():
    assert _modelo(_config("groq"), "groq").default_role_map["system"] == "system"
    assert _modelo(_config("openai"), "openai").default_role_map["system"] == "developer"
    compat = BauerConfig.model_validate({"model": {"provider": "openai", "name": "m1"},
                                         "openai": {"host": "http://vllm.local:8000", "api_key": "k"}})
    assert _modelo(compat, "openai").default_role_map["system"] == "system"


def test_openrouter_pede_o_custo_real():
    assert _modelo(_config("openrouter"), "openrouter").extra_body == {"usage": {"include": True}}


def test_azure_envia_api_version():
    assert _modelo(_config("azure"), "azure").default_query["api-version"]


def test_provider_desconhecido_falha_em_vez_de_cair_no_ollama():
    with pytest.raises(RuntimeAdapterError, match="desconhecido"):
        _modelo(_config("groq"), "nao-existe")


def test_provider_sem_endereco_falha():
    config = BauerConfig.model_validate({"model": {"provider": "databricks", "name": "m1"}})
    with pytest.raises(RuntimeAdapterError, match="sem endereço"):
        _modelo(config, "databricks")


def test_credencial_que_encerraria_a_cli_vira_erro_do_run(monkeypatch):
    def sai(cfg):
        raise SystemExit(1)

    monkeypatch.setattr("bauer.commands._runtime._build_client", sai)
    with pytest.raises(RuntimeAdapterError, match="indisponível"):
        _modelo(_config("copilot"), "copilot")


def test_ollama_recebe_contexto_do_doctor_so_para_o_mesmo_modelo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = BauerConfig.model_validate({"model": {"provider": "ollama", "name": "m1", "requested_context": 4096}})
    (tmp_path / ".runtime_state.json").write_text(json.dumps(
        {"configured_provider": "ollama", "configured_model": "m1", "context": {"applied": 16384}}), encoding="utf-8")
    modelo = _modelo(config, "ollama")
    assert modelo.options == {"num_ctx": 16384}
    assert modelo.get_request_params()["think"] is False
    assert _modelo(config, "ollama", "m2").options == {"num_ctx": 4096}


@pytest.mark.parametrize("config", [None, SimpleNamespace(model=SimpleNamespace(provider="", name=""))])
def test_sem_modelo_configurado_da_erro_em_vez_de_eco(monkeypatch, config):
    monkeypatch.delenv("BAUER_AGNO_OFFLINE_MODEL")
    with pytest.raises(RuntimeAdapterError, match="Nenhum modelo configurado"):
        AgnoRuntimeAdapter(config=config)._build_model({})


def test_dependencia_ausente_vira_erro_claro(monkeypatch):
    def falta(*args):
        raise ImportError("`anthropic` not installed")

    monkeypatch.setattr(agno_models, "build_agno_model", falta)
    with pytest.raises(RuntimeAdapterError, match="dependência do provider 'anthropic' ausente"):
        _modelo(_config("anthropic"), "anthropic")


@pytest.mark.parametrize("texto,esperado", [
    ('[{"type":"estoque_do_prodiço","parameters":{"codigo":"A7"}}]', True),  # phi4-mini, real
    ('{"name": "estoque_do_produto", "arguments": {"codigo": "A7"}}', True),  # qwen2.5-coder, real
    ('```json\n{"name": "x", "arguments": {}}\n```', True),
    ('Use {"name": "x", "arguments": {}} para chamar.', False),
    ('{"name": "Ana", "idade": 30}', False),
    ('{"name": "x", "arguments": {}, "preco": 3}', False),
    ("[]", False), ("4817 unidades", False), (None, False),
])
def test_reconhece_chamada_de_tool_escrita_como_texto(texto, esperado):
    assert agno_models.is_textual_tool_call(texto) is esperado


@pytest.mark.parametrize("com_tool,esperado", [(True, "failed"), (False, "completed")])
def test_chamada_escrita_como_texto_nao_termina_como_sucesso(tmp_path, monkeypatch, com_tool, esperado):
    from agno.models.response import ModelResponse

    modelo = _modelo_eco()
    monkeypatch.setattr(type(modelo), "invoke", lambda self, *a, **k: ModelResponse(
        role="assistant", content='{"name": "outra_tool", "arguments": {}}'))
    executadas = []

    def estoque() -> str:
        """Consulta o estoque."""
        executadas.append(1)
        return "1"

    adapter = AgnoRuntimeAdapter(adapter_config={"db_file": str(tmp_path / "a.db"), "workspace": str(tmp_path)})
    fim = adapter.run_agent({"task": "oi", "agent_spec": {
        "id": "a", "agno_model": modelo, "tools": [estoque] if com_tool else []}})
    assert fim["status"] == esperado
    assert executadas == []
    if com_tool:
        assert "escolha outro modelo" in fim["error"]


def _modelo_eco():
    from bauer.core.runtime.adapters.agno_adapter import OfflineAgnoModel

    return OfflineAgnoModel(id="eco")


def test_login_do_chatgpt_entrega_o_stream_aos_poucos():
    from agno.models.message import Message

    from bauer.core.runtime.adapters.chatgpt_oauth_model import build_chatgpt_oauth_model

    lidos = []

    class Cliente:
        def chat_stream_events(self, *args, **kwargs):
            for n in range(3):
                lidos.append(n)
                yield {"type": "text_delta", "delta": str(n)}

    modelo = build_chatgpt_oauth_model(Cliente(), "m")
    stream = modelo.invoke_stream([Message(role="user", content="oi")], Message(role="assistant"))
    assert next(stream).content == "0"
    assert lidos == [0]


@pytest.mark.parametrize("modo", ["run", "stream", "arun"])
def test_login_do_chatgpt_informa_os_tokens_de_cada_chamada(modo):
    import asyncio

    from agno.agent import Agent

    from bauer.core.runtime.adapters.chatgpt_oauth_model import build_chatgpt_oauth_model

    class Cliente:
        vez = 0
        last_usage: dict = {}

        def chat_stream_events(self, *args, **kwargs):
            self.last_usage = {}
            self.vez += 1
            if self.vez == 1:
                yield {"type": "tool_call", "tool_call": {
                    "id": "c1", "type": "function", "function": {"name": "estoque", "arguments": "{}"}}}
            else:
                yield {"type": "text_delta", "delta": "pronto"}
            self.last_usage = {"input_tokens": 100, "output_tokens": 10,
                               "input_tokens_details": {"cached_tokens": 40}}

    def estoque() -> str:
        """Consulta o estoque."""
        return "1"

    agente = Agent(model=build_chatgpt_oauth_model(Cliente(), "m"), tools=[estoque], telemetry=False)
    if modo == "run":
        metricas = agente.run("oi").metrics
    elif modo == "arun":
        metricas = asyncio.run(agente.arun("oi")).metrics
    else:
        metricas = [e for e in agente.run("oi", stream=True, stream_events=True) if e.event == "RunCompleted"][0].metrics
    assert (metricas.input_tokens, metricas.output_tokens, metricas.cache_read_tokens) == (200, 20, 80)


def test_chave_de_api_da_openai_nao_e_tratada_como_login_do_chatgpt():
    """O painel entrega o cliente ativo; com chave de API as tools sumiam."""
    from bauer.chatgpt_backend import ChatGPTBackendClient
    from bauer.commands._runtime import _build_client

    config = _config("openai")
    spec = {"provider": "openai", "model": "m1"}
    com_chave = AgnoRuntimeAdapter(config=config, chatgpt_client=_build_client(config))._build_model(spec)
    com_login = AgnoRuntimeAdapter(config=config, chatgpt_client=ChatGPTBackendClient("token"))._build_model(spec)
    assert type(com_chave).__name__ == "OpenAIChat"
    assert type(com_login).__name__ == "ChatGPTOAuthModel"
