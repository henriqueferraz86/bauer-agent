# Sprint 93 — `/loop` da web e do Telegram pelo Agno

Plano 069, fase 2, últimos caminhos. Empilhada sobre a sprint 92.

## Objetivo

`POST /loop` e o `/loop` do Telegram executam pelo Agno, sem mudar admissão, relatório
final, estados do painel nem persistência da conversa.

## Critérios de aceite

- Limites de tempo, custo, ferramentas e rodadas valem, também dentro da rodada.
- Cancelar e kill-switch param, inclusive durante a espera por um provider sobrecarregado.
- O painel mostra texto, ferramenta em uso e nova tentativa enquanto a rodada corre.
- Falha passageira do provider não repete uma ação já feita.
