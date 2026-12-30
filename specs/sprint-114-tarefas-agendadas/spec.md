# Sprint 114: tarefas agendadas

## Pedido
Ver em Autonomia contínua o que está agendado, as últimas execuções, o que falhou e o que deu certo, e
a qual projeto cada tarefa pertence. E a tarefa precisa de fato rodar no horário.

## Regras
1. A tarefa é um pedido em texto, executado como um turno do chat, com o modelo, o custo e o kill-switch dele.
2. Ação sensível espera a decisão no painel, mesmo com a política em `audit`.
3. "Sem projeto" usa o workspace padrão, nunca o projeto que estiver ativo na tela.
4. Cada horário roda no máximo uma vez: a próxima data é gravada antes de executar.
5. Atraso de até uma hora é tolerado; acima disso a execução é registrada como perdida.
6. No máximo duas tarefas ao mesmo tempo, intervalo mínimo de cinco minutos e 50 tarefas.
7. Uma tarefa agendada não cria outra.

## Achados desta fase
- `AutomationStore` perdia contagens quando duas threads gravavam a mesma tarefa. Corrigido.
- O container roda em UTC; "todo dia às 9h" rodaria em outra hora. Corrigido com `BAUER_TIMEZONE`.
- `/chat` informava sempre o modelo padrão no campo `model`, mesmo com o automático ligado. Corrigido.

## Lacunas para a próxima fase
- `bauer cron` guarda no workspace e cria cartões no quadro; continua separado desta aba (plano 037).
- Jobs antigos de comando não aparecem na aba, só no `cronjob list`.
- Em Runs, a tarefa agendada aparece com o canal `mcp`.
- O AgentOS não cria tarefas agendadas; só o painel e o chat dele.
