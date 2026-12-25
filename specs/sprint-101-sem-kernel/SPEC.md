# Sprint 101 — Sem Kernel

Fase 7, a última do plano 069.

## Objetivo

`bauer/core/kernel` e `bauer kernel` deixam de existir. `bauer.agno_runtime` é a única governança.

## Aceite

- `core.kernel` não aparece em `bauer/`; `bauer_native` só na tradução de config e de adapter antigos (teste).
- Os desfechos que o Kernel dava nos cenários de governança continuam iguais (gravados antes da remoção).
- `bauer runs approve` continua o run; `deny` e `cancel` o encerram.
- Config antigo sobe com aviso.
- Em `--local`, os reservas vêm de `model.fallback_models_local` e nenhum sai da máquina.
