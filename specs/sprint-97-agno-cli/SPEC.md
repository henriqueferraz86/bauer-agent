# Sprint 97 — chat interativo da CLI pelo Agno

Plano 069, fase 3, quarta parte.

## Critérios de aceite

- `bauer agent` lembra dos turnos anteriores, inclusive das ferramentas usadas.
- Provider reserva assume e continua na sessão, com o modelo dele.
- Ctrl+C cancela só o turno. Erro do provider não derruba a sessão.
- `/loop` respeita tempo, custo e número de ferramentas também dentro da rodada.
- Com ou sem Kernel, o turno é o mesmo. O run registra ferramentas, chamadas e custo.
- `runtime.cli_default_adapter: bauer_native` volta ao motor anterior.
