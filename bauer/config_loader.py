"""Carregador e validador de config.yaml.

Premortem item 11: config desejada NUNCA deve ser confundida com config aplicada.
Este módulo só carrega o desejado. O aplicado vive em runtime_state.

Providers suportados:
  ollama      — Ollama local (padrão)
  openai      — OpenAI oficial ou endpoint OpenAI-compatible
  openrouter  — OpenRouter (200+ modelos: GPT, Claude, Gemini, Llama…)
  opencode    — OpenCode Zen (modelos gratuitos via opencode.ai/zen/v1)
  groq        — Groq (inferência ultra-rápida: llama3, mixtral, gemma)
  mistral     — Mistral AI (mistral-large, codestral, mixtral)
  xai         — xAI Grok (grok-2, grok-beta)
  together    — Together AI (200+ modelos open-source)
  deepseek    — DeepSeek (deepseek-chat / R1)
  anthropic   — Anthropic Claude (claude-3-5-sonnet, haiku, opus)
  gemini      — Google Gemini (gemini-2.0-flash, 1.5-pro, 1.5-flash)
  azure       — Azure OpenAI (deployment personalizado)
  github      — GitHub Models (inferência gratuita via Azure)
  copilot     — GitHub Copilot API (via assinatura Copilot)
  custom      — Alias para openai com base_url personalizado
  cohere      — Cohere Command (command-r-plus, command-a)
  perplexity  — Perplexity AI com busca na web (sonar, sonar-pro)
  fireworks   — Fireworks AI (llama, mixtral, qwen open-source)
  huggingface — HuggingFace Inference API (300k+ modelos)
  cerebras    — Cerebras (wafer-scale, velocidade máxima)
  sambanova   — Sambanova Cloud (inferência empresarial)
  nvidia      — NVIDIA NIM (A100/H100, modelos curados)
  lmstudio    — LM Studio (alternativa local ao Ollama)
  databricks  — Databricks Mosaic AI (serving endpoints)
  moonshot    — Moonshot / Kimi (contexto longo, chinês)
  alibaba     — Alibaba DashScope / Qwen (qwen-max, qwen-plus)
  vertex      — Google Vertex AI (projetos GCP, modelos Gemini/tuned)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import logging
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


DEFAULT_AUTOPILOT_MISSION = (
    "Revisar bugs, segurança, testes e melhorias dos projetos descobertos. "
    "Propor mudanças pequenas e revisáveis pelo dispatcher governado; "
    "nunca fazer alterações destrutivas silenciosamente."
)


class ConfigError(Exception):
    """Erro de configuração com mensagem amigável."""


class _StrictSection(BaseModel):
    """Base para todas as sections: campos desconhecidos são ERRO, não silêncio.

    Premortem (bug real 2026-06-10): `think: false` no config.yaml foi
    silenciosamente ignorado porque ModelSection não tinha o campo — o usuário
    acreditou que a config estava ativa. extra="forbid" converte typos e campos
    não suportados em erro de validação com hint dos campos válidos.
    """
    model_config = ConfigDict(extra="forbid")


class AgentSection(_StrictSection):
    name: str = "Bauer Agent"
    workspace: str = "./workspace"
    tool_timeout_s: float = Field(ge=0.0, le=600.0, default=30.0)
    # Escada de decisão "código mínimo" (inspirada no Ponytail, MIT) no system
    # prompt padrão — prefere reuso/stdlib/uma-linha a abstração nova, sem
    # cortar validação/segurança/acessibilidade. default True = agressivo.
    minimal_code_mode: bool = True
    # Injeta no system prompt a lista de agents especialistas (agents.yaml)
    # e instrui o modelo a delegar via `delegate_task(agent_name=...)` quando
    # a tarefa combinar com um deles. default True = agressivo, mesma
    # filosofia do minimal_code_mode.
    specialist_delegation: bool = True
    # Checkpoint da App Factory: quando um projeto governado cruza o gate para
    # IMPLEMENTATION (7 docs de planejamento preenchidos), pausa e oferece
    # Revisar / Desenvolver (dispara /loop, opcionalmente semeia o kanban a
    # partir do BACKLOG.md) / Continuar manual. Só em terminal interativo —
    # degrada para no-op em canal/CI. default True.
    planning_checkpoint: bool = True
    # Auto-injeção de skill: casa cada turno com as skills (pacote + usuário) e
    # injeta o conteúdo da mais relevante no contexto SE o match for confiante
    # (overlap coefficient >= 0.30, medido). Na dúvida injeta nada (falha
    # seguro). Faz as skills DISPARAREM sozinhas em vez de ficarem só no
    # catálogo. default True.
    skill_auto_inject: bool = True
    # Streaming da resposta no terminal (plano 028 F1): o texto aparece
    # enquanto o modelo escreve, em vez de cair inteiro no fim do turno. Vale
    # só para terminal interativo — sem TTY o caminho continua sendo a
    # impressão única no fim. false = comportamento anterior. default True.
    stream_response: bool = True
    # Cor de acento da interface (plano 028). Nome de `theme.PALETAS` — ex.:
    # "violeta" (padrão), "teal" (o Bauer clássico), "lima", "ouro"…
    # Trocável ao vivo com Ctrl+T ou `/theme`; a escolha é gravada aqui.
    accent: str = "violeta"
    # Backend do task-store (achado #10 da auditoria 023). "markdown" = o
    # TASKS.md legado (WorkspaceManager); "sqlite" = o kernel kanban_db
    # (WorkspaceManagerSqlite), que o swarm/specify/boards já usam.
    # É um switch ÚNICO de propósito: todos os call sites resolvem o backend
    # pela mesma factory, então a virada move todo mundo de uma vez — trocar
    # um consumidor isolado criaria split-brain (leria uma base vazia).
    # ANTES de virar para "sqlite", migre os dados: `bauer kanban-migrate`.
    # default "markdown" = conservador, comportamento atual preservado.
    task_backend: Literal["markdown", "sqlite"] = "markdown"


class ObservabilitySection(_StrictSection):
    """Rastreamento distribuído opcional via Langfuse.

    Requer: pip install langfuse
    Env vars: LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY (preferidos ao config.yaml).
    Host padrão: https://cloud.langfuse.com — ou URL self-hosted.
    """
    langfuse_enabled: bool = False
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_public_key: str = ""   # ou LANGFUSE_PUBLIC_KEY no .env (preferido)
    langfuse_secret_key: str = ""   # ou LANGFUSE_SECRET_KEY no .env (preferido)


class OpenAICompatSection(_StrictSection):
    """Configuração para OpenAI e endpoints OpenAI-compatible (LM Studio, vLLM, etc.)."""
    host: str = "https://api.openai.com"
    timeout_seconds: int = Field(ge=1, le=600, default=60)
    api_key: str = ""  # ou via OPENAI_API_KEY no .env
    # Login via browser (ChatGPT Plus/Pro): backend Responses usado pelo Codex.
    # Vazio = usa o padrão (https://chatgpt.com/backend-api/codex).
    chatgpt_base_url: str = ""


class OpenRouterSection(_StrictSection):
    """Configuração para OpenRouter — acessa 200+ modelos com uma chave só.

    Modelos: "openai/gpt-4o-mini", "anthropic/claude-haiku-3",
             "google/gemini-flash-1.5", "meta-llama/llama-3.3-70b-instruct"
    """
    api_key: str = ""  # ou via OPENROUTER_API_KEY no .env
    timeout_seconds: int = Field(ge=1, le=600, default=60)
    # Opcional: identificação do app no OpenRouter (aparece nos rankings)
    http_referer: str = "https://github.com/bauer-agent"
    x_title: str = "Bauer Agent"


class OpencodeSection(_StrictSection):
    """Configuração para OpenCode Zen — modelos gratuitos sem API key.

    Endpoint: https://opencode.ai/zen/v1 (OpenAI-compatible)
    API key:  public (sem custo, sem cadastro)
    Modelos:  deepseek-v4.1-flash-free, mimo-v2.6-flash-free, nemotron-3.5-lightning-free, big-pickle
    """
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class GroqSection(_StrictSection):
    """Groq — inferência ultra-rápida para modelos open-source.

    Endpoint: https://api.groq.com/openai/v1 (OpenAI-compatible)
    Modelos:  llama-3.3-70b-versatile, llama-3.1-8b-instant, mixtral-8x7b, gemma2-9b-it
    Env var:  GROQ_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=30)


class MistralSection(_StrictSection):
    """Mistral AI — modelos europeus de alta qualidade.

    Endpoint: https://api.mistral.ai/v1 (OpenAI-compatible)
    Modelos:  mistral-large-latest, mistral-small-latest, codestral-latest, open-mixtral-8x22b
    Env var:  MISTRAL_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class XAISection(_StrictSection):
    """xAI — modelos Grok da Elon Musk.

    Endpoint: https://api.x.ai/v1 (OpenAI-compatible)
    Modelos:  grok-3, grok-3-mini, grok-2, grok-beta
    Env var:  XAI_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class TogetherSection(_StrictSection):
    """Together AI — 200+ modelos open-source com preços agressivos.

    Endpoint: https://api.together.xyz/v1 (OpenAI-compatible)
    Modelos:  meta-llama/Llama-3.3-70B-Instruct-Turbo, Qwen/Qwen2.5-72B-Instruct, etc.
    Env var:  TOGETHER_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class DeepSeekSection(_StrictSection):
    """DeepSeek — modelos chineses com custo/benefício imbatível.

    Endpoint: https://api.deepseek.com/v1 (OpenAI-compatible)
    Modelos:  deepseek-chat (V3), deepseek-reasoner (R1)
    Env var:  DEEPSEEK_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class AnthropicSection(_StrictSection):
    """Anthropic — Claude family (wire protocol nativo, não OpenAI-compat).

    Endpoint: https://api.anthropic.com/v1
    Modelos:  claude-3-5-sonnet-20241022, claude-3-5-haiku-20241022, claude-3-opus-20240229
    Env var:  ANTHROPIC_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)
    api_version: str = "2023-06-01"


class GeminiSection(_StrictSection):
    """Google Gemini — via endpoint OpenAI-compatible da Google.

    Endpoint: https://generativelanguage.googleapis.com/v1beta/openai/
    Modelos:  gemini-2.0-flash, gemini-1.5-pro, gemini-1.5-flash, gemini-2.5-pro
    Env var:  GEMINI_API_KEY (ou GOOGLE_API_KEY)
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class AzureSection(_StrictSection):
    """Azure OpenAI — OpenAI wire protocol com autenticação e URL customizadas.

    URL: https://{endpoint}/openai/deployments/{deployment}/chat/completions?api-version={api_version}
    Env vars: AZURE_OPENAI_API_KEY, AZURE_OPENAI_ENDPOINT
    """
    api_key: str = ""
    endpoint: str = ""          # ex: https://meu-recurso.openai.azure.com
    deployment: str = ""        # ex: gpt-4o
    api_version: str = "2024-08-01-preview"
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class GithubSection(_StrictSection):
    """GitHub Models — inferência de IA via infraestrutura Azure da Microsoft.

    Endpoint: https://models.inference.ai.azure.com (OpenAI-compatible)
    Auth:     GitHub Personal Access Token (PAT) com permissão padrão
    Modelos:  gpt-4o, gpt-4o-mini, Phi-4, Meta-Llama-3.3-70B-Instruct,
              Mistral-large-2411, DeepSeek-R1, Cohere-command-r-plus
    Env var:  GITHUB_TOKEN
    Tier:     Gratuito com limites generosos (ideal para testes e dev)
    Docs:     https://docs.github.com/en/github-models
    """
    token: str = ""             # GitHub PAT (ghp_... ou github_pat_...)
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class CopilotSection(_StrictSection):
    """GitHub Copilot API — acesso aos modelos via assinatura Copilot.

    Endpoint: https://api.githubcopilot.com (OpenAI-compatible)
    Auth:     Token OAuth do Copilot (obtido via device flow ou IDE)
    Modelos:  gpt-4o, claude-sonnet-4-5, gemini-2.0-flash, o3-mini
    Env var:  COPILOT_TOKEN
    Nota:     Requer assinatura GitHub Copilot ativa
    """
    token: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class CohereSection(_StrictSection):
    """Cohere — Command family com retrieval e tool use nativos.

    Endpoint: https://api.cohere.com/compatibility/v1 (OpenAI-compatible)
    Modelos:  command-a-03-2025, command-r-plus-08-2024, command-r7b-12-2024
    Env var:  COHERE_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class PerplexitySection(_StrictSection):
    """Perplexity AI — modelos com busca na web integrada.

    Endpoint: https://api.perplexity.ai (OpenAI-compatible)
    Modelos:  sonar-pro, sonar, sonar-reasoning, r1-1776
    Env var:  PERPLEXITY_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class FireworksSection(_StrictSection):
    """Fireworks AI — inferência de alta velocidade para modelos open-source.

    Endpoint: https://api.fireworks.ai/inference/v1 (OpenAI-compatible)
    Modelos:  accounts/fireworks/models/llama-v3p3-70b-instruct
    Env var:  FIREWORKS_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=30)


class HuggingFaceSection(_StrictSection):
    """HuggingFace Inference API — acesso a 300k+ modelos open-source.

    Endpoint padrão: https://api-inference.huggingface.co/v1 (já inclui /v1)
    Para Inference Endpoints dedicados, altere host para a URL do endpoint.
    Env var:  HUGGINGFACE_API_KEY ou HF_TOKEN
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=120)
    host: str = "https://api-inference.huggingface.co/v1"


class CerebrasSection(_StrictSection):
    """Cerebras — inferência mais rápida do mercado (wafer-scale).

    Endpoint: https://api.cerebras.ai/v1 (OpenAI-compatible)
    Modelos:  llama3.3-70b, llama3.1-8b, qwen-3-32b
    Env var:  CEREBRAS_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=30)


class SambanovaSection(_StrictSection):
    """Sambanova Cloud — inferência empresarial de alta escala.

    Endpoint: https://api.sambanova.ai/v1 (OpenAI-compatible)
    Modelos:  Meta-Llama-3.3-70B-Instruct, DeepSeek-R1-Distill-Llama-70B
    Env var:  SAMBANOVA_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class NvidiaSection(_StrictSection):
    """NVIDIA NIM — inferência em A100/H100 via NVIDIA Cloud.

    Endpoint: https://integrate.api.nvidia.com/v1 (OpenAI-compatible)
    Modelos:  meta/llama-3.3-70b-instruct, nvidia/llama-3.3-nemotron-super-49b-v1
    Env var:  NVIDIA_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class LMStudioSection(_StrictSection):
    """LM Studio — alternativa local ao Ollama (endpoint OpenAI-compatible).

    Endpoint padrão: http://localhost:1234/v1
    Env var:  LMSTUDIO_HOST (para host customizado)
    """
    host: str = "http://localhost:1234"
    timeout_seconds: int = Field(ge=1, le=600, default=120)
    api_key: str = ""  # LM Studio local não requer API key


class DatabricksSection(_StrictSection):
    """Databricks Mosaic AI — modelos servidos via MLflow no Databricks workspace.

    Endpoint: https://{host}/serving-endpoints (OpenAI-compatible)
    Auth:     Personal Access Token (PAT) do Databricks
    Env vars: DATABRICKS_TOKEN, DATABRICKS_HOST
    """
    host: str = ""           # ex: https://myworkspace.azuredatabricks.net
    api_key: str = ""        # Databricks PAT (env DATABRICKS_TOKEN tem prioridade)
    timeout_seconds: int = Field(ge=1, le=600, default=120)


class MoonshotSection(_StrictSection):
    """Moonshot / Kimi — LLM chinês com foco em contexto longo.

    Endpoint: https://api.moonshot.cn/v1 (OpenAI-compatible)
    Modelos:  moonshot-v1-8k, moonshot-v1-32k, moonshot-v1-128k, kimi-latest
    Env var:  MOONSHOT_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class AlibabaSection(_StrictSection):
    """Alibaba DashScope / Qwen — LLMs da Alibaba Cloud.

    Endpoint: https://dashscope.aliyuncs.com/compatible-mode/v1 (OpenAI-compatible)
    Modelos:  qwen-max, qwen-plus, qwen-turbo, qwen-long, qwen2.5-72b-instruct
    Env vars: ALIBABA_API_KEY ou DASHSCOPE_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class VertexSection(_StrictSection):
    """Google Vertex AI — modelos Gemini/tuned em projetos GCP.

    Endpoint: https://{region}-aiplatform.googleapis.com/v1beta1/projects/{project}/
              locations/{region}/endpoints/openapi (OpenAI-compatible)
    Auth:     Bearer token (gcloud auth print-access-token ou service account)
    Env vars: VERTEX_PROJECT_ID, VERTEX_REGION, VERTEX_ACCESS_TOKEN
    """
    project_id: str = ""          # GCP project ID (env VERTEX_PROJECT_ID)
    region: str = "us-central1"   # GCP region (env VERTEX_REGION)
    access_token: str = ""        # Bearer token (env VERTEX_ACCESS_TOKEN)
    timeout_seconds: int = Field(ge=1, le=600, default=120)


class ReplicateSection(_StrictSection):
    """Replicate — run open-source models in the cloud.

    Endpoint: https://api.replicate.com/v1 (OpenAI-compatible)
    Env var:  REPLICATE_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class NovitaSection(_StrictSection):
    """Novita AI — cost-effective inference for open-source LLMs.

    Endpoint: https://api.novita.ai/v3/openai (OpenAI-compatible)
    Env var:  NOVITA_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class AI21Section(_StrictSection):
    """AI21 Labs — Jamba and Jurassic models.

    Endpoint: https://api.ai21.com/studio/v1 (OpenAI-compatible)
    Env var:  AI21_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class AnyscaleSection(_StrictSection):
    """Anyscale Endpoints — open-source LLMs via Ray infrastructure.

    Endpoint: https://api.endpoints.anyscale.com/v1 (OpenAI-compatible)
    Env var:  ANYSCALE_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class FeatherlessSection(_StrictSection):
    """Featherless AI — lightweight serverless inference.

    Endpoint: https://api.featherless.ai/v1 (OpenAI-compatible)
    Env var:  FEATHERLESS_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class HyperbolicSection(_StrictSection):
    """Hyperbolic — GPU-efficient inference at scale.

    Endpoint: https://api.hyperbolic.xyz/v1 (OpenAI-compatible)
    Env var:  HYPERBOLIC_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class InferenceSection(_StrictSection):
    """Inference.net — fast and affordable LLM inference.

    Endpoint: https://api.inference.net/v1 (OpenAI-compatible)
    Env var:  INFERENCE_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class NcompassSection(_StrictSection):
    """Ncompass — enterprise-grade LLM serving.

    Endpoint: https://api.ncompass.tech/v1 (OpenAI-compatible)
    Env var:  NCOMPASS_API_KEY
    """
    api_key: str = ""
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class CloudflareSection(_StrictSection):
    """Cloudflare Workers AI — run AI at the edge globally.

    Endpoint: https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1
    Env vars: CLOUDFLARE_API_KEY, CLOUDFLARE_ACCOUNT_ID
    """
    api_key: str = ""
    account_id: str = ""    # Cloudflare Account ID (or CLOUDFLARE_ACCOUNT_ID)
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class LeptonSection(_StrictSection):
    """Lepton AI — model serving with simple Python API.

    Endpoint: https://llama3-1-8b.lepton.run/api/v1 (model-specific subdomain)
    Env var:  LEPTON_API_KEY
    """
    api_key: str = ""
    subdomain: str = ""     # model-specific subdomain (e.g. "llama3-1-8b")
    timeout_seconds: int = Field(ge=1, le=600, default=60)


class FallbackModel(BaseModel):
    """Par (provider, name) para fallback automático de modelo."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    name: str


class ModelProfileSpec(BaseModel):
    """Modelo de um tier do roteador (Fase 12 / Sprint 34).

    Mapeado em `model.profiles` (fast/balanced/coding/heavy → provider+model).
    O ModelRouter heurístico decide o tier; este spec resolve o modelo concreto."""

    model_config = ConfigDict(extra="forbid")

    provider: str = ""
    model: str = ""


class ModelSection(_StrictSection):
    provider: Literal[
        "ollama", "openai", "openrouter", "opencode", "custom",
        "groq", "mistral", "xai", "together", "deepseek",
        "anthropic", "gemini", "azure",
        "github", "copilot",
        "cohere", "perplexity", "fireworks", "huggingface",
        "cerebras", "sambanova", "nvidia", "lmstudio",
        "databricks", "moonshot", "alibaba", "vertex",
        # G16a — new providers
        "replicate", "novita", "ai21", "anyscale",
        "featherless", "hyperbolic", "inference", "ncompass",
        "cloudflare", "lepton",
    ] = "ollama"
    name: str
    requested_context: int = Field(ge=512, le=1_000_000, default=8192)
    minimum_context: int = Field(ge=512, le=1_000_000, default=8192)
    auto_downgrade_context: bool = True
    think: bool | None = None  # Ollama only: desativa thinking mode (gemma4, qwq, etc.)
    fallback_models: list[FallbackModel] = Field(
        default_factory=list,
        description="Modelos alternativos (provider+name) quando o principal falha.",
    )
    # Irmao de `fallback_models`, usado com `--local`. Existe pelo mesmo motivo
    # do `profiles_local`: sem par, escolher rodar local obrigaria a trocar o
    # socorro da NUVEM tambem — e ai o modo normal perderia a rede de seguranca
    # grande para viabilizar o modo local. Com dois campos, nenhum modo perde.
    fallback_models_local: list[FallbackModel] = Field(
        default_factory=list,
        description="Fallback usado com --local (so providers locais).",
    )
    # Mantido para compatibilidade — ignorado se fallback_models estiver preenchido
    fallback_providers: list[str] = Field(
        default_factory=list,
        description="[deprecated] Use fallback_models.",
    )
    # Fase 12 / Sprint 34 — tiers do roteador por tipo/complexidade de tarefa.
    # fast/balanced/coding/heavy → provider+model. Opcional (vazio = sem routing).
    profiles: dict[str, ModelProfileSpec] = Field(
        default_factory=dict,
        description="Perfis de modelo por tier (fast/balanced/coding/heavy).",
    )
    # Conjunto ALTERNATIVO de tiers, usado por `--local`. Existe porque desligar
    # o roteamento para rodar local jogaria fora a parte útil dele — escolher o
    # modelo certo para cada tipo de tarefa. Com dois conjuntos, o roteamento
    # continua e só muda para ONDE aponta.
    profiles_local: dict[str, ModelProfileSpec] = Field(
        default_factory=dict,
        description="Perfis por tier usados com --local (só providers locais).",
    )
    # Liga o roteamento por-turno (usa `profiles`). Opt-in: enquanto False, todo
    # turno usa o modelo primário. Requer profiles configurados.
    router_enabled: bool = Field(
        default=False,
        description="Ativa o roteamento por tipo/complexidade de tarefa (usa profiles).",
    )
    # Conjuntos de tiers por PROVIDER ativo. Quando o provider corrente (o que
    # `/model` troca ao vivo) tem entrada aqui, ela substitui `profiles` só
    # naquele turno. Existe porque `profiles` sozinho é um conjunto FIXO —
    # trocar de provider via `/model` não mudava para onde os tiers apontavam,
    # e um turno podia cair num provider sem credencial que o usuário nunca
    # escolheu. Provider sem entrada aqui cai em `profiles` como sempre.
    profiles_by_provider: dict[str, dict[str, ModelProfileSpec]] = Field(
        default_factory=dict,
        description="Perfis de tier por provider ativo (chave = model.provider).",
    )

    @field_validator("minimum_context")
    @classmethod
    def _min_le_req(cls, v: int, info) -> int:
        req = info.data.get("requested_context")
        if req is not None and v > req:
            raise ValueError(
                f"minimum_context ({v}) não pode ser maior que requested_context ({req})"
            )
        return v


class OllamaSection(_StrictSection):
    host: str = "http://localhost:11434"
    timeout_seconds: int = Field(ge=1, le=600, default=30)
    api_key: str = ""  # Bearer token para Ollama remoto protegido por proxy


class ServeSection(_StrictSection):
    host: str = "127.0.0.1"  # default seguro — bind apenas local; use 0.0.0.0 só com api_key
    port: int = Field(ge=1, le=65535, default=8000)
    api_key: str = ""  # Bearer token para proteger o bauer serve (ou BAUER_SERVE_API_KEY no .env)
    # Auth da SPA usa sessão HttpOnly e mantém api_key para CLI/integrações.
    # Só entra em ação quando api_key também está configurada.
    web_auth_enabled: bool = True
    auth_session_hours: int = Field(ge=1, le=8760, default=168)
    auth_google_client_id: str = ""  # ou BAUER_AUTH_GOOGLE_CLIENT_ID
    deployment_mode: Literal["local", "reverse_proxy"] = "local"
    public_url: str = ""  # URL HTTPS pública quando deployment_mode=reverse_proxy
    workers: int = Field(ge=1, le=8, default=1)
    rate_limit_requests: int = Field(ge=0, default=60)   # max requests por IP/key por janela; 0 = desativado
    rate_limit_window_s: float = Field(ge=1.0, default=60.0)  # janela em segundos
    rate_limit_per_key: bool = False   # True = limitar por API key em vez de por IP
    # Proxies cujo X-Forwarded-For pode ser acreditado. IP, CIDR ou "*".
    # VAZIO (default) = o header é IGNORADO e vale o peer do socket. Isso é
    # deliberado: X-Forwarded-For é escolhido pelo cliente, e confiar nele sem
    # lista tornava o rate limit contornável (bastava variar o header a cada
    # request para ganhar um bucket novo) e o dict de buckets ilimitado.
    # Atrás de um reverse proxy, configure com o CIDR dele — senão o limite
    # agrupa todos os clientes no IP do proxy.
    trusted_proxies: list[str] = []
    cors_origins: list[str] = []       # origens CORS permitidas; vazio = CORS desativado; ["*"] = todas
    enable_gzip: bool = True           # compressão GZip para respostas > 1 KB
    enable_access_log: bool = False    # gravar JSON access log por request (método, path, status, latência)


class KernelSection(_StrictSection):
    """Governança dos runs (``bauer.agno_runtime``). O nome da seção é o histórico.

    **Ligado por default (HARNESS-020).** Toda execução passa por
    ``Governance``: estados persistidos, ``policy_check`` antes do LLM,
    kill-switch central, eventos e — com ``evaluator_enabled`` — quality gates
    antes de concluir.

    Era opt-in enquanto 9 caminhos de execução não passavam pelo Kernel: ligar
    a flag naquele estado a faria mentir. Depois do S8 todos passam (contato
    100%, custódia 79% — o teto estrutural), então o default virou.

    Motivo concreto para virar, e não só simetria: ``load_config`` NÃO mescla o
    config do diretório com o de ``$BAUER_HOME`` — o primeiro que existir vence.
    Com default ``False``, qualquer projeto com ``config.yaml`` próprio e sem
    seção ``kernel:`` desligava a governança inteira sem ninguém notar. Medido:
    ``bauer agent run-one`` numa pasta assim não criava Run nenhum. Com default
    ``True``, herdar governança é o comportamento normal e desligar exige
    escrever ``enabled: false``.
    """

    enabled: bool = True
    max_retries: int = Field(ge=0, default=0)          # re-tentativas por executor
    retry_backoff_s: float = Field(ge=0.0, default=1.0)  # espera linear entre tentativas
    # Quality gates antes de concluir. LIGADO por default: sem isto nenhum gate
    # roda, e "o agente nao pode declarar sucesso sem validacao" (criterio 4 do
    # plano) fica sendo aspiracao. Os gates default sao baratos — checagens de
    # string no output — e o de testes so dispara quando o run MUDOU arquivos.
    evaluator_enabled: bool = True
    max_replans: int = Field(ge=0, default=1)          # loop evaluating→planning (budget)
    # Gate de testes (S11): roda os testes do projeto antes de concluir um run
    # que MUDOU arquivos. Opt-in porque custa tempo real — e porque num projeto
    # com suíte lenta o teto abaixo é o que separa governança de refém.
    # Ligado por default junto do evaluator. Era opt-in enquanto podia reprovar
    # projeto herdado vermelho; o modo regressao (ratchet) fechou esse buraco, e
    # o gate NAO dispara em turno que nao mudou arquivo — quem nao mexe em codigo
    # nao paga nada.
    tests_gate: bool = True
    tests_gate_timeout_s: int = Field(ge=1, default=600)
    # Pulso de vida do run, para o recovery distinguir "trabalhando" de
    # "travado". `updated_at` so se move em mudanca de estado, e um run pode
    # passar meia hora legitimamente dentro do executor ou dos gates (os dois
    # acima valem 600s CADA) — sem pulso, o recovery marcava failed um run vivo.
    # Tem de ser bem menor que o `max_age_s` do recovery (900s). 0 desliga.
    heartbeat_interval_s: float = Field(ge=0.0, default=30.0)
    # "regressao" (default): reprova so falha NOVA em relacao ao baseline —
    # projeto herdado vermelho nao trava todo run autonomo. "estrito":
    # qualquer falha reprova; correto so onde a suite ja e verde.
    tests_gate_mode: str = "regressao"

    @model_validator(mode="before")
    @classmethod
    def _ignora_executores_reserva(cls, dados: Any) -> Any:
        """``fallback_adapters`` valia para o Kernel; hoje só há um executor."""
        if not isinstance(dados, dict) or "fallback_adapters" not in dados:
            return dados
        if "kernel.fallback_adapters" not in _AVISADAS:
            _AVISADAS.add("kernel.fallback_adapters")
            logging.getLogger("bauer.config").warning(
                "kernel.fallback_adapters não tem mais efeito: use model.fallback_models. Apague do config.")
        return {k: v for k, v in dados.items() if k != "fallback_adapters"}


#: motor que existiu até a sprint 100; configs antigas ainda o citam
MOTOR_REMOVIDO = "bauer_native"
_AVISADAS: set[str] = set()


def _adapters_padrao() -> dict[str, dict[str, Any]]:
    """Adapters default do runtime.

    Era um `lambda` inline no Field. mypy infere o retorno do lambda pelos
    VALORES: como os dicts internos misturam bool/str/int, o join vira
    `dict[str, object]`, que não casa com o `dict[str, Any]` declarado no
    campo. A anotação explícita aqui resolve — sem `# type: ignore`, e sem
    afrouxar o tipo do campo.
    """
    return {
        "agno": {
            "enabled": True,
            "mode": "sdk",
            "base_url": "http://localhost:7777",
            "timeout_s": 120,
        },
    }


class RuntimeSection(_StrictSection):
    profile: Literal["low", "medium", "high"] = "low"
    ram_limit_mb: int = Field(ge=512, default=4096)
    safety_margin_mb: int = Field(ge=0, default=1024)
    default_adapter: str = "agno"
    # Só o canal Telegram: `agno` ou, experimental, `agentos_http`.
    telegram_default_adapter: Literal["agno", "agentos_http"] = "agno"
    adapters: dict[str, dict[str, Any]] = Field(default_factory=_adapters_padrao)

    @model_validator(mode="before")
    @classmethod
    def _troca_motor_removido(cls, dados: Any) -> Any:
        """Config de antes da remoção do motor nativo continua subindo, pelo Agno."""
        if not isinstance(dados, dict):
            return dados
        dados, trocadas = dict(dados), []
        for chave in ("default_adapter", "cli_default_adapter", "telegram_default_adapter"):
            valor = dados.get(chave)
            if isinstance(valor, str) and valor.strip().lower().replace("-", "_") == MOTOR_REMOVIDO:
                dados[chave] = "agno"
                trocadas.append(f"runtime.{chave}")
        if "cli_default_adapter" in dados and "runtime.cli_default_adapter" not in trocadas:
            trocadas.append("runtime.cli_default_adapter")
        adapters = dados.get("adapters")
        if isinstance(adapters, dict) and MOTOR_REMOVIDO in adapters:
            dados["adapters"] = {k: v for k, v in adapters.items() if k != MOTOR_REMOVIDO}
            trocadas.append(f"runtime.adapters.{MOTOR_REMOVIDO}")
        novas = [c for c in trocadas if c not in _AVISADAS]
        if novas:
            _AVISADAS.update(novas)
            logging.getLogger("bauer.config").warning(
                "Motor nativo removido: usando Agno. Apague do config: %s", ", ".join(novas))
        dados.pop("cli_default_adapter", None)
        return dados

    @field_validator("telegram_default_adapter", mode="before")
    @classmethod
    def _normalize_telegram_default_adapter(cls, value: Any) -> Any:
        # Preserve the channel selector's case/whitespace tolerance while
        # keeping Literal validation strict after normalization.
        return value.strip().lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _validate_telegram_agentos(self) -> "RuntimeSection":
        if self.telegram_default_adapter != "agentos_http":
            return self
        adapter = self.adapters.get("agentos_http", {})
        required = ("base_url", "agent_id", "jwt_issuer", "jwt_audience")
        if (adapter.get("enabled") is not True or adapter.get("experimental_read_only") is not True
                or any(not isinstance(adapter.get(key), str) or not adapter[key].strip() for key in required)):
            raise ValueError("agentos_http exige enabled, experimental_read_only, base_url, agent_id, jwt_issuer e jwt_audience")
        return self


class RouterSection(_StrictSection):
    enabled: bool = False
    router_model: str = "qwen3:0.6b"
    code_model: str = "smollm3"
    reasoning_model: str = "phi4-mini"
    direct_model: str = "qwen3:0.6b"


class DecisionSection(_StrictSection):
    """Decisor estruturado opcional para classificação e roteamento.

    Jev nunca executa tools nem substitui Kernel/policy. Quando desligado, o
    Bauer mantém o roteador heurístico local e não faz nenhuma chamada externa.
    """

    jev_enabled: bool = False
    fallback_enabled: bool = True
    api_key: str = ""  # prefira TYPESAFE_API_KEY no ambiente/.env
    endpoint: str = "https://api.typesafe.ai/v1/systemone"
    model: str = "jev-latest"
    timeout_seconds: float = Field(ge=0.1, le=30.0, default=2.0)
    min_confidence: float = Field(ge=0.0, le=1.0, default=0.65)
    memory_enabled: bool = True


class LoggingSection(_StrictSection):
    level: Literal["debug", "info", "warning", "error"] = "info"
    file: str | None = "./logs/bauer.log"


class ToolsSection(_StrictSection):
    shell_enabled: bool = False
    # Pesquisa web é parte do runtime padrão; não exige edição manual do config.
    web_enabled: bool = True
    safe_mode: bool = True
    # Teto de 1 h: um `docker compose build` ou uma suíte longa passa fácil
    # dos 300 s que eram o máximo (sprint 83). O padrão continua 30 s.
    timeout_seconds: int = Field(ge=1, le=3600, default=30)
    max_output_kb: int = Field(ge=1, le=1000, default=50)
    # Teto de tool calls por SESSÃO do ToolRouter. 0 = sem limite (sprint 80).
    max_tool_calls: int = Field(ge=0, default=0)
    # Cap de tool calls DENTRO DE UM ÚNICO TURNO do chat interativo (proteção
    # anti-loop de bauer/agent.py::MAX_TOOL_TURNS) — diferente de
    # max_tool_calls acima, que é o teto por SESSÃO inteira do ToolRouter.
    # Mensagem de erro quando estoura: "Limite de N tool calls atingido
    # neste turno."
    max_tool_turns: int = Field(ge=0, default=150)  # 0 = sem limite (sprint 79)
    # Toolset enxuto: se não-vazio, SÓ estas tools são expostas ao modelo.
    # Encolhe o prompt (as 79 tools = ~14k tokens) — essencial p/ modelos locais
    # em CPU. Vazio = todas as tools. Ex.: [web_search, web_fetch, read_file,
    # list_dir, run_command, datetime_now, calculate].
    tool_allowlist: list[str] = Field(default_factory=list)
    # Quando tool_allowlist está VAZIO e o modelo é local (provider ollama) com
    # contexto pequeno, aplica automaticamente um toolset enxuto embutido — as
    # ~79 tools (~14k tokens) estouram contextos pequenos e o Ollama TRUNCA o
    # prompt silenciosamente. True = protege por padrão; False = expõe todas.
    # Um tool_allowlist explícito sempre tem precedência sobre este automático.
    auto_tool_allowlist: bool = True
    # Comandos de SHELL extras liberados para run_command, além da allowlist
    # fixa embutida (git, python, npm, pytest...) em bauer/shell_runner.py.
    # Vazio = só a allowlist padrão. Ex.: [docker, docker-compose, kubectl].
    # Ainda passam pela denylist (sempre bloqueada) e pelo safe_mode (risco
    # médio exige confirm=true).
    extra_allowed_commands: list[str] = Field(default_factory=list)
    # Confirmação interativa de comando perigoso no chat (só em terminal TTY).
    # Em vez de BLOQUEAR em silêncio um comando fora da allowlist, pergunta:
    # [e]xecutar uma vez / [s]essão / [a]always (grava no ~/.bauer/approvals.yaml)
    # / [n]egar. O "always" ENSINA o allowlist — pergunta uma vez, nunca mais.
    # Degrada para o comportamento antigo (negar) em canal/serve/CI (sem TTY) e
    # no /loop (que tem motor de aprovação próprio). default True.
    confirm_commands: bool = True
    # Captura de voz e transcrição via Whisper (local ou cloud).
    # `bauer voice listen` ativa microfone. Requer sounddevice + numpy para
    # captura, e faster-whisper (local offline) OU Groq/OpenAI API key para
    # transcrição. Default False (feature opt-in, já que deps são pesadas).
    voice_input_enabled: bool = False


class MemorySection(_StrictSection):
    """Configuração de memória semântica e seu orçamento de recursos."""

    semantic_indexing_enabled: bool = True
    semantic_indexing_debounce_s: float = Field(ge=0.0, le=60.0, default=0.5)
    semantic_indexing_batch_size: int = Field(ge=1, le=256, default=16)


class LoopSection(_StrictSection):
    """Orçamento de segurança e política de aprovação do modo `/loop`.

    O `/loop` roda o agente sozinho, turno após turno, sem confirmação
    humana a cada passo — estes limites existem para conter o "blast
    radius" de uma tarefa que entra em loop ou sai do previsto.

    NB: max_tool_calls é o orçamento do LOOP INTEIRO e precisa ser
    confortavelmente MAIOR que tools.max_tool_turns (teto por rodada, default
    150). O default é ``0`` = sem limite nos quatro campos, por decisão do
    operador (sprint 79); antes o default era um número enorme, que o banner
    mostrava como se fosse um teto (sprint 85). Também não há teto escondido
    de chamadas ao modelo ou de tokens de saída.
    """
    # 0 = sem limite (sprint 79), nos quatro campos abaixo.
    max_minutes: int = Field(ge=0, default=0)
    max_tool_calls: int = Field(ge=0, default=0)
    max_cost_usd: float = Field(ge=0.0, default=0.0)
    max_rounds: int = Field(ge=0, default=0)
    approval_mode: Literal["threshold", "deny_all", "yolo"] = "threshold"
    approval_risk_threshold: float = Field(ge=0.0, le=1.0, default=0.4)


class AutopilotSection(_StrictSection):
    """Contrato de configuração do autopilot persistente.

    Esta seção descreve limites e intenção do controlador; ela não inicia
    trabalho sozinha. A decisão de exigir uma missão quando não há objetivos
    persistidos depende do estado do runtime e pertence ao controller, não ao
    parser de YAML.
    """

    enabled: bool = False
    # Vazio significa que o controller deve usar o workspace recebido pelo
    # runtime; manter o caminho fora do parser evita resolver paths no boot.
    workspace: str = Field(default="", max_length=2048)
    poll_interval_s: float = Field(ge=1.0, le=86400.0, default=30.0)
    max_active_goals: int = Field(ge=1, default=1)
    max_replans_per_goal: int = Field(ge=0, default=1)
    mission: str = Field(default=DEFAULT_AUTOPILOT_MISSION, max_length=4000)
    # Propostas livres do modelo ficam opt-in; o MVP trabalha com missão e
    # objetivos persistidos declarados pelo operador.
    allow_model_proposals: bool = False
    approval_mode: Literal["threshold", "deny_all", "yolo"] = "threshold"
    # Limites por objetivo/ciclo. O controller futuro deve aplicar o mínimo
    # entre estes valores e os limites globais do loop/runtime.
    max_minutes: int = Field(ge=1, default=525_600)
    max_tool_calls: int = Field(ge=1, default=100_000_000)
    max_cost_usd: float = Field(ge=0.0, default=1_000_000.0)


class FleetSection(_StrictSection):
    """Configuração do supervisor que coordena vários workspaces.

    O fleet é opt-in e nunca trata a raiz como um workspace executável. Ele
    descobre somente subdiretórios que parecem projetos e inicia um runtime
    isolado para cada um.
    """

    enabled: bool = False
    root: str = ""
    poll_interval_s: float = Field(ge=1.0, le=86400.0, default=30.0)
    max_projects: int = Field(ge=1, le=1000, default=20)
    max_parallel_projects: int = Field(ge=1, le=1000, default=20)
    max_depth: int = Field(ge=1, le=8, default=1)
    require_project_marker: bool = True
    include: list[str] = Field(default_factory=list, max_length=1000)
    exclude: list[str] = Field(default_factory=list, max_length=1000)
    auto_restart: bool = True
    max_restarts_per_project: int = Field(ge=0, le=100, default=5)
    start_kanban: bool = False
    kanban_base_port: int = Field(ge=1024, le=65500, default=8765)


class ContinuousAutonomyTarget(_StrictSection):
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    type: Literal["http_health", "docker_container", "process"] = "http_health"
    url: str = Field(default="", max_length=2048)
    interval_s: float = Field(ge=1.0, le=86400.0, default=60.0)
    timeout_s: float = Field(ge=0.1, le=60.0, default=5.0)
    expected_status: int = Field(ge=100, le=599, default=200)
    enabled: bool = True
    auto_recover: bool = False
    recovery_action: Literal["docker_recover", "process_restart"] | None = None
    container_name: str | None = Field(default=None, max_length=128)
    process_name: str | None = Field(default=None, max_length=128)
    process_command: list[str] = Field(default_factory=list, max_length=32)
    max_recovery_attempts: int = Field(ge=0, le=5, default=2)
    recovery_cooldown_s: float = Field(ge=1.0, le=86400.0, default=60.0)
    auto_discovered: bool = False

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        if value and not value.startswith(("http://", "https://")):
            raise ValueError("url deve começar com http:// ou https://")
        return value

    @model_validator(mode="after")
    def _recovery_contract(self):
        if self.type == "http_health" and not self.url:
            raise ValueError("alvos HTTP precisam de url")
        if self.type == "docker_container" and not self.container_name:
            raise ValueError("docker_container precisa de container_name")
        if self.type == "process" and (not self.process_name or not self.process_command):
            raise ValueError("process precisa de process_name e process_command")
        if self.auto_recover:
            expected = "docker_recover" if self.type == "docker_container" else "process_restart" if self.type == "process" else None
            if self.recovery_action != expected:
                raise ValueError(f"recovery_action inválida para type={self.type}")
        return self


ContinuousAutonomyAction = Literal["retry_health_check", "docker_recover", "process_restart"]
_DEFAULT_CONTINUOUS_AUTONOMY_ACTIONS: tuple[ContinuousAutonomyAction, ...] = (
    "retry_health_check",
    "docker_recover",
    "process_restart",
)


def _default_continuous_autonomy_actions() -> list[ContinuousAutonomyAction]:
    return list(_DEFAULT_CONTINUOUS_AUTONOMY_ACTIONS)


class ContinuousAutonomySection(_StrictSection):
    enabled: bool = False
    check_interval_s: float = Field(ge=1.0, le=86400.0, default=60.0)
    targets: list[ContinuousAutonomyTarget] = Field(default_factory=list)
    voice_enabled: bool = False
    alert_level: Literal["off", "important", "all"] = "important"
    allowlisted_actions: list[ContinuousAutonomyAction] = Field(
        default_factory=_default_continuous_autonomy_actions
    )


class McpServerEntry(_StrictSection):
    """Configuração de um servidor MCP individual.

    Exemplo em config.yaml:
        mcp:
          servers:
            filesystem:
              command: ["npx", "-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
              timeout: 30
            meu_server:
              command: ["python", "-m", "meu_mcp_server"]
              env:
                MY_VAR: valor
              cwd: /tmp/projeto
    """
    command: list[str] | str = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    timeout: float = Field(ge=1.0, le=300.0, default=30.0)
    cwd: str | None = None
    #: Servidor MCP remoto (HTTP/SSE) em vez de processo local. Exclusivo com
    #: `command` — ex.: GitMCP, que serve qualquer repo publico por URL.
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("command")
    @classmethod
    def _normalize_command(cls, v: list[str] | str) -> list[str]:
        if isinstance(v, str):
            return v.split()
        return v

    @model_validator(mode="after")
    def _exige_um_transporte(self) -> "McpServerEntry":
        # Sem isto, `url` num servidor que tambem tem `command` seria ignorado em
        # silencio — o servidor subiria por stdio e ninguem entenderia por que.
        if bool(self.command) == bool(self.url):
            raise ValueError(
                "servidor MCP precisa de EXATAMENTE um transporte: "
                "`command` (processo local via stdio) ou `url` (HTTP/SSE remoto)."
            )
        return self


class McpSection(_StrictSection):
    """Configuração de servidores MCP (Model Context Protocol) stdio.

    Servidores são iniciados sob demanda quando a tool mcp_call é usada.
    """
    servers: dict[str, McpServerEntry] = Field(default_factory=dict)


class AuxiliarySlot(_StrictSection):
    """One auxiliary-client slot — points to a (provider, model) pair.

    Both fields default to empty, meaning "use the main model.name from
    config.yaml". Set them per-slot to route specific tasks (decomposition,
    triage, compression) to a cheaper / faster model than the main agent.

    Example in config.yaml::

        auxiliary:
          kanban_decomposer:
            provider: groq
            model: llama-3.3-70b-versatile
          triage_specifier:
            provider: openai
            model: gpt-4o-mini
          compression_model: {}   # falls back to main model
    """
    provider: str = ""   # Empty → fall back to main model.provider
    model: str = ""      # Empty → fall back to main model.name


class AuxiliarySection(_StrictSection):
    """Auxiliary LLM slots — cheap/fast models for routine subtasks.

    Each slot is consumed by a specific Bauer subsystem:
      - `kanban_decomposer`  — kanban_decompose.decompose_task() (Wave 3)
      - `triage_specifier`   — kanban_specify.specify_task() (Wave 3)
      - `compression_model`  — context compression
      - `background_reviewer`— background_review (G10)
      - `approval_model`     — llm_approval de tools de alto risco (G4)
      - `vision_model`       — tools de visão: browser_vision/vision_analyze/
                               video_analyze (G18.4; ex: ollama 'llava')
      - `intent_router`      — Bauer OS Command Palette: texto livre → skill
                               (os_intent.route_intent)

    All slots default to empty → the main `model.name` is used. This keeps
    the system working out of the box; users opt-in to per-slot routing as
    they tune for cost.
    """
    kanban_decomposer:  AuxiliarySlot = AuxiliarySlot()
    triage_specifier:   AuxiliarySlot = AuxiliarySlot()
    compression_model:  AuxiliarySlot = AuxiliarySlot()
    background_reviewer: AuxiliarySlot = AuxiliarySlot()
    approval_model:     AuxiliarySlot = AuxiliarySlot()
    vision_model:       AuxiliarySlot = AuxiliarySlot()
    intent_router:      AuxiliarySlot = AuxiliarySlot()


class WebSection(_StrictSection):
    """Configuração de backends web para web_search e web_fetch.

    Backends de busca (search_backend):
      auto      — auto-detecção: brave → searxng → ddgs → wikipedia  (padrão)
      ddgs      — DuckDuckGo via biblioteca ddgs (open, sem chave; requer pip install ddgs)
      searxng   — SearXNG self-hosted (open-source/AGPL, metabusca; requer searxng_url)
      wikipedia — Wikipedia MediaWiki API (open/CC BY-SA, sem chave, sem dependência;
                  preciso para fatos/entidades; é o fallback garantido do auto)
      brave     — Brave Search API (requer brave_api_key ou BRAVE_API_KEY no .env)

    Backends de extração (extract_backend):
      auto     — auto-detecção: crawl4ai → httpx  (padrão)
      httpx    — httpx + BeautifulSoup (leve, sempre disponível)
      crawl4ai — crawl4ai (LLM-friendly Markdown, requer: pip install crawl4ai)
    """
    search_backend: str = "auto"
    extract_backend: str = "auto"
    searxng_url: str = "http://localhost:8080"
    brave_api_key: str = ""          # ou BRAVE_API_KEY no .env
    wikipedia_lang: str = "en"       # idioma da Wikipedia (en = mais completa; pt, es, ...)
    max_results: int = Field(ge=1, le=20, default=5)
    max_chars: int = Field(ge=100, le=50_000, default=5000)
    timeout_seconds: int = Field(ge=1, le=60, default=15)
    cache_ttl_seconds: int = Field(ge=0, le=86_400, default=300)  # cache de busca/extração (0 = off)


class TelegramSection(_StrictSection):
    """Canal Telegram — bot conversacional via long-polling.

    Token: prefira TELEGRAM_BOT_TOKEN no .env (bot_token aqui é fallback).
    Segurança: allowed_users vazio NEGA todo mundo; para liberar geral é
    preciso allow_all: true explícito (não recomendado).
    """
    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    enabled: bool = False
    bot_token: str = ""                  # ou TELEGRAM_BOT_TOKEN no .env (preferido)
    allowed_users: list[int] = Field(default_factory=list)  # ids numéricos do Telegram
    allow_all: bool = False              # true = responde qualquer usuário (cuidado)
    poll_interval: float = Field(ge=0.5, le=60.0, default=2.0)
    max_msgs_per_minute: int = Field(ge=1, le=600, default=20)
    model_allowlist: list[str] = Field(default_factory=list)  # se preenchida, só esses modelos aparecem no /model


class DiscordSection(_StrictSection):
    """Canal Discord — bot conversacional via Gateway WebSocket.

    Requer extra: pip install 'bauer-agent[gateway]' (websockets).
    O bot precisa do intent MESSAGE_CONTENT habilitado no Developer Portal.
    Token: prefira DISCORD_BOT_TOKEN no .env.
    """
    enabled: bool = False
    bot_token: str = ""                  # ou DISCORD_BOT_TOKEN no .env (preferido)
    allowed_users: list[str] = Field(default_factory=list)     # ids de usuário (snowflakes)
    allowed_guilds: list[str] = Field(default_factory=list)    # vazio = qualquer guild
    allowed_channels: list[str] = Field(default_factory=list)  # vazio = qualquer canal
    allow_all: bool = False
    mention_only: bool = True            # em guild só responde se mencionado; DM sempre responde
    max_msgs_per_minute: int = Field(ge=1, le=600, default=20)


class SlackSection(_StrictSection):
    """Canal Slack — bot conversacional via Socket Mode (sem URL pública).

    Requer extra: pip install 'bauer-agent[gateway]' (websockets).
    Tokens: prefira SLACK_BOT_TOKEN (xoxb-…) e SLACK_APP_TOKEN (xapp-…) no
    .env. O app precisa ter Socket Mode habilitado e um App-Level Token com
    escopo connections:write.
    """
    enabled: bool = False
    bot_token: str = ""                  # ou SLACK_BOT_TOKEN no .env (preferido)
    app_token: str = ""                  # ou SLACK_APP_TOKEN no .env (preferido)
    allowed_users: list[str] = Field(default_factory=list)     # ids de usuário (U…)
    allowed_channels: list[str] = Field(default_factory=list)  # vazio = qualquer canal
    allow_all: bool = False
    mention_only: bool = True            # em canais só responde se mencionado; DM sempre responde
    max_msgs_per_minute: int = Field(ge=1, le=600, default=20)


class PostizSection(_StrictSection):
    """Integração com Postiz — agendamento/publicação em redes sociais.

    Self-hosted (docker-compose) ou hospedado (api.postiz.com). Token:
    prefira POSTIZ_API_KEY no .env.
    """
    api_url: str = "https://api.postiz.com"
    api_key: str = ""  # ou POSTIZ_API_KEY no .env (preferido)


class GatewaySection(_StrictSection):
    """Bauer Gateway — runtime unificado de canais + entrega do outbox.

    ``allow_internal_webhooks`` is an explicit opt-in for trusted on-premise
    receivers. It remains false by default to prevent SSRF through outbox
    webhook targets.
    """
    outbox_drain_interval_s: int = Field(ge=1, le=3600, default=15)
    allow_internal_webhooks: bool = False


class UiSection(_StrictSection):
    """Aparência e contrato de privacidade da interface.

    `truecolor` existe por um motivo específico: o SSH encaminha `TERM` e NÃO
    encaminha `COLORTERM`. Numa sessão remota o Bauer vê `TERM=xterm` e conclui
    8 cores — os 17 acentos colapsam em meia dúzia e o gradiente do logo vira
    listra, mesmo com um terminal moderno do outro lado.

    A tentação é `export COLORTERM=truecolor` no `~/.bashrc`. É a solução
    errada: COLORTERM afirma uma capacidade do terminal CONECTADO AGORA, e
    fixá-la no rc afirma isso sempre — inclusive quando for falso (console
    básico, `screen` sem truecolor, cliente antigo). E vale para TODO programa
    que respeita a variável (git, bat, delta, nvim), não só para o Bauer.

    Aqui a preferência fica no escopo certo: vale só para o Bauer, viaja com o
    config, e não mente para mais ninguém.

      auto (padrão) — detecta como o Rich detecta
      sim           — força 24 bits (use quando SEU terminal suporta e o SSH
                      não avisa)
      nao           — força a paleta reduzida (útil para testar a degradação)
    """

    truecolor: Literal["auto", "sim", "nao"] = "auto"
    mode: Literal["rich", "compact", "plain"] = "rich"
    emojis: bool = True
    # Chat seguro por padrão: detalhes de execução continuam no contexto
    # interno do agente, mas não atravessam a fronteira da interface.
    show_tool_calls: bool = False
    show_tool_results: bool = False
    show_debug_events: bool = False
    redact_sensitive_data: bool = True


class BauerConfig(_StrictSection):
    agent: AgentSection = AgentSection()
    ui: UiSection = UiSection()
    model: ModelSection
    ollama: OllamaSection = OllamaSection()
    openai: OpenAICompatSection = OpenAICompatSection()
    openrouter: OpenRouterSection = OpenRouterSection()
    opencode: OpencodeSection = OpencodeSection()
    groq: GroqSection = GroqSection()
    mistral: MistralSection = MistralSection()
    xai: XAISection = XAISection()
    together: TogetherSection = TogetherSection()
    deepseek: DeepSeekSection = DeepSeekSection()
    anthropic: AnthropicSection = AnthropicSection()
    gemini: GeminiSection = GeminiSection()
    azure: AzureSection = AzureSection()
    github: GithubSection = GithubSection()
    copilot: CopilotSection = CopilotSection()
    cohere: CohereSection = CohereSection()
    perplexity: PerplexitySection = PerplexitySection()
    fireworks: FireworksSection = FireworksSection()
    huggingface: HuggingFaceSection = HuggingFaceSection()
    cerebras: CerebrasSection = CerebrasSection()
    sambanova: SambanovaSection = SambanovaSection()
    nvidia: NvidiaSection = NvidiaSection()
    lmstudio: LMStudioSection = LMStudioSection()
    databricks: DatabricksSection = DatabricksSection()
    moonshot: MoonshotSection = MoonshotSection()
    alibaba: AlibabaSection = AlibabaSection()
    vertex: VertexSection = VertexSection()
    # G16a — new providers
    replicate: ReplicateSection = ReplicateSection()
    novita: NovitaSection = NovitaSection()
    ai21: AI21Section = AI21Section()
    anyscale: AnyscaleSection = AnyscaleSection()
    featherless: FeatherlessSection = FeatherlessSection()
    hyperbolic: HyperbolicSection = HyperbolicSection()
    inference: InferenceSection = InferenceSection()
    ncompass: NcompassSection = NcompassSection()
    cloudflare: CloudflareSection = CloudflareSection()
    lepton: LeptonSection = LeptonSection()
    runtime: RuntimeSection = RuntimeSection()
    kernel: KernelSection = KernelSection()
    logging: LoggingSection = LoggingSection()
    tools: ToolsSection = ToolsSection()
    memory: MemorySection = MemorySection()
    loop: LoopSection = LoopSection()
    autopilot: AutopilotSection = AutopilotSection()
    fleet: FleetSection = FleetSection()
    continuous_autonomy: ContinuousAutonomySection = ContinuousAutonomySection()
    web: WebSection = WebSection()
    mcp: McpSection = McpSection()
    serve: ServeSection = ServeSection()
    router: RouterSection = RouterSection()
    auxiliary: AuxiliarySection = AuxiliarySection()
    telegram: TelegramSection = TelegramSection()
    discord: DiscordSection = DiscordSection()
    slack: SlackSection = SlackSection()
    postiz: PostizSection = PostizSection()
    gateway: GatewaySection = GatewaySection()
    observability: ObservabilitySection = ObservabilitySection()
    decision: DecisionSection = DecisionSection()


def _valid_fields_for(section_name: str) -> str:
    """Retorna lista legível dos campos válidos de uma section do BauerConfig."""
    field_info = BauerConfig.model_fields.get(section_name)
    if field_info is None:
        # Nível raiz: lista as sections válidas
        return ", ".join(sorted(BauerConfig.model_fields))
    annotation = field_info.annotation
    if annotation is not None and hasattr(annotation, "model_fields"):
        return ", ".join(sorted(annotation.model_fields))
    return ""


class ConfigNotFoundError(ConfigError):
    """Não existe config em nenhum dos lugares procurados."""


def resolve_config_path(path: str | Path = "config.yaml") -> Path:
    """Resolve QUAL config.yaml será realmente lido.

    Ordem de busca:
      1. Caminho fornecido (ou "config.yaml" no cwd)
      2. ~/.bauer/config.yaml  ($BAUER_HOME/config.yaml)

    Existe como função pública porque quem EXIBE o caminho (o `bauer doctor`
    e o boot do `bauer serve`) precisa mostrar o arquivo carregado, não o
    pedido. Os dois imprimiam `path.resolve()` cru, então rodar de um
    diretório sem config.yaml anunciava `/tmp/config.yaml` — um arquivo
    inexistente — enquanto lia o de $BAUER_HOME. Justamente a confusão que
    aquela linha foi criada para acabar.

    Levanta ConfigError quando nenhum dos dois existe.
    """
    p = Path(path)
    if p.exists():
        return p

    from .paths import config_path as _config_path

    fallback = _config_path()
    if fallback.exists():
        return fallback
    raise ConfigNotFoundError(
        f"Arquivo de config não encontrado: {p}\n"
        f"Também tentei: {fallback}\n"
        f"Execute 'bauer init' para criar a configuração inicial."
    )


def load_config(path: str | Path = "config.yaml") -> BauerConfig:
    """Lê e valida config.yaml. Aplica .env automaticamente. Levanta ConfigError em falha.

    Ordem de busca em `resolve_config_path`.
    """
    p = resolve_config_path(path)

    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML inválido em {p}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"Conteúdo de {p} precisa ser um mapeamento YAML no topo.")

    try:
        cfg = BauerConfig(**raw)
    except ValidationError as exc:
        # Pydantic produz mensagens longas; reformata pra ficar útil.
        lines: list[str] = []
        for e in exc.errors():
            loc = "/".join(str(x) for x in e["loc"])
            if e.get("type") == "extra_forbidden":
                # Campo desconhecido — quase sempre typo. Lista os campos válidos
                # da section para o usuário se localizar sem abrir o código.
                section_name = str(e["loc"][0]) if e["loc"] else ""
                valid = _valid_fields_for(section_name)
                hint = f" Campos válidos de '{section_name}': {valid}" if valid else ""
                lines.append(f"  - {loc}: campo desconhecido (typo?).{hint}")
            else:
                lines.append(f"  - {loc}: {e['msg']}")
        raise ConfigError(f"Config inválida em {p}:\n" + "\n".join(lines)) from exc

    # Aplica .env (procura na mesma pasta do config.yaml e na cwd)
    from .env_loader import apply_env_to_config, load_dotenv
    for env_candidate in [p.parent / ".env", Path(".env")]:
        if env_candidate.exists():
            load_dotenv(env_candidate)
            break
    apply_env_to_config(cfg)

    return cfg


def config_do_turno(path: str | Path | None, provider: str, model: str) -> BauerConfig:
    """Config para executar um turno.

    Sem arquivo (servidor embutido, sessão aberta por código), vale o provider e
    o modelo que a sessão já tem. Arquivo que existe e não valida continua erro.
    """
    try:
        return load_config(path or "config.yaml")
    except ConfigNotFoundError:
        return BauerConfig.model_validate({"model": {"provider": provider or "ollama", "name": model}})


def validate_config_file(path: str | Path = "config.yaml") -> tuple[bool, str]:
    """Versão pronta-pra-CLI: retorna (ok, mensagem)."""
    try:
        cfg = load_config(path)
    except ConfigError as exc:
        return False, str(exc)
    return True, (
        f"OK — provider={cfg.model.provider}, modelo={cfg.model.name}, "
        f"requested_context={cfg.model.requested_context}, "
        f"profile={cfg.runtime.profile}"
    )
