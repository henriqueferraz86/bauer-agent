# Sprint 88 — `bauer benchmark` pelo Agno

Plano 069, fase 2, primeiro caminho.

## Objetivo

Executar `bauer benchmark run` pelo Agno e criar a função de turno único que os
próximos caminhos (`agent run-one`, `bauer run`, `/loop`) vão reaproveitar.

## Escopo

- `bauer/core/runtime/agno_turn.py`.
- `bauer/commands/benchmark_cmd.py`.

## Fora de escopo

- `tools/media.py`: faz chamadas avulsas ao cliente do provider, sem o laço do
  motor nativo. Não há o que migrar.
- `bauer/benchmark.py`: nenhum comando o usa, só testes. Sai na fase 6, junto com
  `run_one_turn`.

## Critérios de aceite

- O run do benchmark registra `runtime_adapter=agno`, a contagem de tools e os
  eventos correlacionados ao `run_id`.
- Falha do modelo termina como `failed`, com o motivo.
