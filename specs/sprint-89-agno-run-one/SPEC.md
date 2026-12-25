# Sprint 89 — `bauer agent run-one` pelo Agno

Plano 069, fase 2, segundo caminho. Empilhada sobre a sprint 88.

## Objetivo

`agent run-one`, usado por `delegate_task`, `voice ask` e `voice chat`, executa
sempre pelo Agno, ainda sob custódia do Kernel.

## Escopo

- `bauer/commands/agent_cmd.py::agent_run_one` com `run_agno_turn`.
- Adaptador: cliente com chave de API da OpenAI deixa de ser tratado como login
  do ChatGPT.

## Critérios de aceite

- Especialista, modelo do especialista, `--local` e código de saída 1 na falha
  continuam funcionando.
- O run registra `runtime_adapter=agno` e a contagem de tools.
