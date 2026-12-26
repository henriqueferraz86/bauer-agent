# Sprint 102: `bauer daemon` executa as tarefas do quadro

## Problema

O daemon importava `kanban_db.get_next_ready_task` e chamava `TaskDispatcher.run_task`.
Nenhum dos dois existe. O primeiro erro era engolido e o daemon rodava em falso; o
segundo cairia num caminho que marcava a tarefa como concluída sem executá-la.

## Decisões

1. O daemon usa o `TaskDispatcher`, com o mesmo quadro do painel e do `bauer dispatch`.
2. Só executa o que foi liberado (`dispatch: true`). O status `READY` não basta: o
   quadro SQLite promove `TODO` sem dependências.
3. Metas do autopilot e nós de orquestração ficam com os próprios despachantes.
4. A tarefa roda em `bauer run`, com custo, tempo, ferramentas e aprovação limitados.
   O saldo é reservado por worker e o consumo real volta por um relatório fora do
   workspace. Sem relatório, cobra-se o teto.
5. Erro de infraestrutura chega ao supervisor e, se persistir, derruba o daemon.
6. O kill-switch do workspace impede novas reservas.

## Fora desta sprint

- O despachante chama `orchestrate run --max-cost` para metas do autopilot, opção que
  o comando não tem. Corrigir isso liga outra execução autônoma e pede decisão.
- `stop --force` mata o daemon; a tarefa em curso termina sozinha, limitada pelos tetos.
- Chamadas ao modelo contam no saldo ao fim de cada tarefa, não durante.
