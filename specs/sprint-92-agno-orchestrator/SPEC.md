# Sprint 92 — orquestrador pelo Agno

Plano 069, fase 2, quarto caminho. Empilhada sobre a sprint 91.

## Objetivo

Os passos com ferramentas de `bauer orchestrate` e do chat (`orquestrar`) executam
pelo Agno, sem mudar plano, ondas, retomada nem síntese.

## Critérios de aceite

- O passo usa o modelo escolhido pelo `ModelRouter` e enxerga os passos anteriores.
- Falha do provider repete o passo; Ctrl+C e kill-switch não.
- Os passos em paralelo não compartilham histórico.
