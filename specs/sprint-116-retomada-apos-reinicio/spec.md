# Sprint 116: aviso, retomada e atividade visível

## Problema
Reiniciar o Bauer no meio de um pedido deixava a execução "trabalhando" para sempre, apagava do histórico o
que já tinha sido feito e mostrava só "tente novamente".

## Regras
1. Ao subir, o serve fecha as execuções de `/stream`, `/chat` e `/mcp` cujo turno morreu. No Linux vale a trava da
   conversa entre processos; no Windows, o processo do último pulso.
2. A conversa ganha o pedido, as ações registradas (para o modelo) e um aviso curto (para a pessoa). Ação sem
   desfecho é dita como tal.
3. Só pedido do chat do painel é retomado sozinho, uma vez, se o corte foi há até 15 minutos e o bloqueio
   geral está desligado. Nos outros casos o aviso pede "continue".
4. A retomada usa as mesmas regras e aprovações do chat. Aprovação pendente do pedido cortado expira.
5. O chat mostra a última ação, há quanto tempo, e "Sem sinal" após 95 s sem pulso. O tempo é medido no servidor.
6. Conexão encerrada sem fim de resposta é tratada como corte: o chat busca no servidor o que foi gravado.
7. `bauer runtime wait-idle` espera os pedidos em andamento; use antes de atualizar.

## Lacunas
- `/loop` cortado por reinício não é fechado nem retomado.
- Aprovação de entrada (antes de o turno começar) não volta a ser acompanhada depois de um reinício.
- Fechar a aba no meio de um pedido ainda o cancela.
- Não repetir ação depende de o modelo seguir as anotações; não há bloqueio no código.
