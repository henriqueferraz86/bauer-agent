# Sprint 98 — Governança pelo Agno

Fase 4 do plano 069.

## Objetivo

Ter, fora do Kernel, a governança que os comandos vão usar na fase 5, com o mesmo desfecho.

## Aceite

- Kill-switch, policy negada, aprovação, orçamento estourado e gate reprovado terminam
  igual no Kernel e na `Governance`.
- Hook que quebra bloqueia o run.
- Cancelar em um processo interrompe o run em outro.
- Só o runtime inicia execução do Agno, e nenhum hook cru é passado a ele.
