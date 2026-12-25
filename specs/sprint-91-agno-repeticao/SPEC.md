# Sprint 91 — proteção contra repetição no Agno

Plano 069, fase 2. Empilhada sobre a sprint 90. O operador escolheu construir para
o Agno em vez de portar o laço antigo.

## Objetivo

Todo agente montado pelo adaptador Agno para de repetir chamadas sem progresso.

## Critérios de aceite

- Leitura idêntica devolve o resultado anterior sem executar; qualquer ação com
  efeito invalida essa memória.
- Ação com efeito e tool desconhecida nunca são respondidas de memória.
- Falha repetida avisa o modelo; insistência bloqueia a chamada.
- Cinco repetições seguidas encerram o turno, com o motivo na resposta.
- Cancelamento e aprovação não contam como falha. Um run não afeta outro.
