# Arquitetura — Sprint 89

- O Kernel abre e fecha o run; `run_agno_turn` é só o executor.
- O modo do system prompt vem de `runtime_capability.modo_do_motor_agno()`: sempre
  nativo, porque o Agno só executa function calling estruturado.
- O histórico do Agno fica junto da raiz de runtime do Kernel. Cada chamada usa
  uma sessão própria (`run-one-<run_id>`), sem herdar conversa.
- O caminho que chamava o adaptador configurado em `runtime.default_adapter` só
  servia a dublês de teste e foi removido.

## Chave de API da OpenAI

O painel e os canais passam o cliente ativo em `chatgpt_client`. Com chave de API,
o adaptador montava `ChatGPTOAuthModel` sobre um `OpenAIClient`, sem suporte a
tools. Agora esse cliente é ignorado e a conexão vem de `agno_models`.

## Mudança de comportamento

Modelos sem function calling nativo (phi4-mini, qwen2.5-coder:3b) deixam de
executar tools no `run-one`; a execução termina em falha, com o motivo.
