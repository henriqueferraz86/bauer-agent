# Sprint 119: arrastar um card chama o agente (plano 071, etapa 3)

## O que muda

- Arrastar com o mouse, ou "Mover para" no card (celular e teclado). Se o card mudou enquanto a tela estava aberta, o painel avisa em vez de sobrescrever.
- **Em andamento** chama o agente, direto na pasta do projeto e com as mesmas aprovações do chat. Um card por vez em cada projeto, até dois projetos ao mesmo tempo; os demais ficam na fila.
- **Concluída** só marca como feita. **Bloqueada** para o agente. **Falhou** só o Bauer usa.
- Card mal descrito é detalhado antes. Se sobrar dúvida, ele para e espera a resposta.
- O agente recebe título, descrição, comentários e o que já foi feito. O card termina em "Concluída" só se o agente disser que concluiu; sem isso, ele insiste uma vez e depois bloqueia.
- Aprovação sem resposta em 10 minutos libera o projeto. "Aprovar e continuar" vale uma vez, só para a ação idêntica. Negar bloqueia com o motivo.
- Modelo que para de responder: espera 10 s e 30 s e continua do que já foi feito, sem renovar o limite do card.
- Limites por card: 60 minutos (sem contar a espera por aprovação), 200 ações e US$ 1. A parada geral também vale.
- Reinício no meio: o card vai para "Bloqueada" com aviso e a fila continua.

## Verificado

- Testes com os dois armazenamentos: execução única sob disputa, fila, parada, falha, limite, aprovação, reinício e alteração por outra pessoa.
- Com modelo real, numa cópia isolada: concluir, aprovar na hora, aprovar atrasado, negar, parar, reiniciar à espera de aprovação, e arrastar no navegador.

## Erros achados no caminho e corrigidos

- Soltar rápido não movia o card, e coluna vazia só aceitava no topo.
- Aprovar atrasado não dizia ao agente que a ação estava liberada.
- Execução cortada à espera de aprovação ficava aberta para sempre.
- Falha passageira do modelo derrubava o card.

## Lacunas para as próximas etapas

- O resultado depende do modelo: um card foi dado como concluído com um exemplo errado. A instrução agora exige conferir, mas não há verificação independente. Avaliar na etapa 4, antes do modo automático.
- O chat ainda pode mudar o status de um card em execução. O resultado atrasado é descartado, mas o agente segue até o fim.
- Cards em "Pronta" criados pelo chat seriam pegos pelo modo automático: decidir na etapa 4.
- A data de criação do card aparece em UTC, e à noite mostra o dia seguinte.
- Fora do Bauer: um provedor do OpenRouter para o DeepSeek (StreamLake) apaga as marcas de bloco de código quando há ferramentas e streaming. O DeepInfra não faz isso.
