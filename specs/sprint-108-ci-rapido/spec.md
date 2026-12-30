# Sprint 108 — CI mais rápido

Medido em 2026-12-30: 31 min por PR (julho: 15). Caminho crítico: Windows/3.11 (23 min) e,
só depois, a cobertura (7,5 min), que repetia a suíte. Fila: segundos.

- Windows em 4 partes por nome de teste; sem dependência nova.
- Cobertura na rodada Linux/3.11, que já roda a suíte inteira.
- Sem montagem para Mac (PR e release): decisão do dono em 2026-12-30, não é alvo.
- Rodada antiga da mesma PR é cancelada; push na master, nunca.

Meta: até 10 min, a confirmar na primeira rodada.
