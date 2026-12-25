# Sprint 99 — Chamadores sem o Kernel

Fase 5 do plano 069.

## Objetivo

Todos os pontos de entrada usam `bauer.agno_runtime`. O Kernel fica no repositório, sem uso, até a fase 7.

## Aceite

- Nenhum import de `core.kernel` em `bauer/`, `evals/` e `deploy/` fora do próprio pacote (teste).
- Kill-switch e cancelamento alcançam AgentOS, equipes, agendador e `bauer kernel run`.
- Aprovação pendente e run preso criados pelo Kernel são concluídos e recuperados depois da troca.
- `bauer benchmark` respeita os limites de `loop:`.
