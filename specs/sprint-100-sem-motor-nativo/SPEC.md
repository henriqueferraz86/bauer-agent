# Sprint 100 — Sem motor nativo

Fase 6 do plano 069.

## Objetivo

O Agno é o único motor. O laço próprio do Bauer e o protocolo de tools por texto deixam de existir.

## Aceite

- `bauer_native` só aparece em `bauer/` na tradução de config e de adapter antigos.
- Config, tarefa agendada e ficha de agente antigas sobem e rodam pelo Agno; o config avisa uma vez.
- Chat, `/stream`, `/v1`, CLI, `/loop`, `bauer run`, canais e equipes mantêm o contrato.
- O `/loop` para quando a proteção contra repetição encerra a rodada.
- Todo import interno resolve (teste).

## Fora do escopo

Remover `core/kernel/` (fase 7).
