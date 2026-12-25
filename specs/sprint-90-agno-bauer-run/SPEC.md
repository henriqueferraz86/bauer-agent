# Sprint 90 — `bauer run` pelo Agno

Plano 069, fase 2, terceiro caminho. Empilhada sobre a sprint 89.

## Objetivo

`bauer run` executa cada rodada pelo Agno, ainda sob custódia do Kernel, sem
perder histórico, fallback de provider, limites, veredito nem Ctrl+C.

## Critérios de aceite

- A rodada seguinte enxerga a conversa e as tools das anteriores.
- 429 e 503 trocam de provider; 401 não. O próximo provider sabe o que já foi feito.
- Tempo, custo, teto de tools e kill-switch também param no meio da rodada.
- O custo das chamadas concluídas é contado mesmo quando a rodada falha.
- `RESULTADO:` decide o desfecho; Ctrl+C sai com 130 e run `cancelled`.
