# Sprint 103: metas do autopilot executam, com teto e botão de parada

## Problema

O despachante enviava cada passo de uma meta ao `orchestrate run`, com `--max-cost` e
`--max-tool-calls`, opções que o comando não tem. Todo passo falhava. Mesmo sem elas a
meta não concluiria: a prova exigida para fechar o passo só é gravada pelo `bauer run`.

## Decisões

1. O passo de uma meta roda em `bauer run`, com o saldo da meta como teto de custo,
   tempo e ferramentas, e com `autopilot.approval_mode`.
2. Falha, falta de prova ou custo desconhecido bloqueiam o passo, sem repetir: o gasto
   da tentativa não entra no saldo.
3. O kill-switch vale onde quer que o operador o ligue: workspace, pasta do supervisor
   (painel e CLI) e a execução em curso. O run da meta usa um registro privado e antes
   não enxergava nenhum deles. Vale também para o `bauer daemon`.
4. O agente não fecha a própria meta; o resultado dele vira comentário e o despachante
   confere a prova.
5. A reserva dura mais que o tempo da meta, para outro processo não a tomar.
6. O worker em segundo plano recebe `BAUER_HOME` e o tipo de quadro do despachante: ele
   roda em outra pasta e escolheria outro quadro e outro login.

## Fora desta sprint

- Ligar o autopilot. Ele continua desligado por padrão.
- Os tetos padrão do autopilot são muito altos (decisão da sprint 79). Quem ligar deve
  definir `max_cost_usd`, `max_minutes` e `max_tool_calls`.
