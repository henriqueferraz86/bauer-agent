# Sprint 120: modo automático por projeto e conferência (plano 071, etapa 4)

## O que muda

- Botão **Automático** no quadro, por projeto, **desligado por padrão**. Ligado, o Bauer executa os cards de "Pronta", um por vez, por prioridade.
- Mesmo caminho do card arrastado: mesmas aprovações, limites, parada e registro. O que a pessoa arrasta passa na frente, e um card nunca roda duas vezes.
- Só pega card que alguém mandou para "Pronta". Ligar o modo libera os que já estão lá, e o painel diz quantos são. "A fazer" nunca é tocado.
- Limites por dia em cada projeto: 10 cards e US$ 2 de início. Ao atingir um deles, ou com três falhas seguidas, desliga e avisa.
- Card que espera a pessoa só segura os que dependem dele. O bloqueio geral pausa sem mexer em card nenhum.
- Depois de um reinício volta como estava, sem repetir o card cortado.
- **Conferência:** antes de "Concluída", outro agente, só com leitura, confere cada item de "pronto quando". Se reprovar, o primeiro corrige uma vez; se reprovar de novo, ou não der para conferir, vai para "Bloqueada" com o motivo. Vale também para card arrastado.
- **Modelo mudo:** parar e os limites valem mesmo com o modelo sem responder, no card e no chat. Depois de 10 minutos de silêncio conta como falha passageira. Modelo local não tem esse limite.

## Verificado

- Testes com os dois armazenamentos: ordem, limites, falhas, dependência, reinício, bloqueio geral, disputa com card arrastado e conferência.
- Com modelo real, numa cópia isolada: vários cards em ordem sem clique, reinício no meio, limite do dia e um erro plantado que a conferência pegou.
- Com um servidor de modelo que mantém a conexão aberta sem responder: silêncio e parada.

## Erros achados no caminho e corrigidos

- Com o modelo mudo, nem "Parar" nem o limite de tempo valiam até chegar o próximo pedaço da resposta.
- No celular, os botões do topo do quadro ficavam fora da tela.

## Lacunas para as próximas etapas

- A conferência só lê. O que exige rodar é conferido pelas ações registradas, e ela depende da qualidade do modelo.
- Ela dobra parte do custo e soma alguns segundos por card.
- Com assinatura o gasto pode aparecer zerado; aí vale o limite de cards.
- Card cortado por reinício conta a reserva inteira (até US$ 1) no gasto do dia, porque o valor real se perde.
- O agente pode criar arquivo que o card não pediu para fazer os testes rodarem. A conferência não reprova isso.
- O modo automático e o antigo `bauer daemon` usam a mesma trava do quadro, mas limites separados. O daemon continua desligado.
