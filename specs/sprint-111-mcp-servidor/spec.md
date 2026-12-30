# Sprint 111: Bauer Agent como servidor MCP

## Objetivo

Outro assistente (o primeiro é o Bauer Voice, pelo Hermes) pede trabalho ao Bauer Agent por MCP,
sem abrir o painel e sem ganhar os poderes do operador.

## Decisões

- Porta própria (8011), no mesmo processo do painel. Só sobe com `BAUER_MCP_KEY` (32 caracteres ou mais).
  A chave não abre o painel, e a do painel não abre esta porta.
- O compose publica a porta só no loopback da máquina. Pedido com cabeçalho `Origin` é recusado.
- Cinco funções: `bauer_pedir`, `bauer_andamento`, `bauer_parar`, `bauer_projetos`, `bauer_quadro`.
  Não existe função de aprovar.
- O turno externo vale como `enforce` mesmo que `BAUER_SERVE_POLICY` seja `audit` ou `off`: ação que
  pede aprovação espera o clique no painel. A regra vale por turno e não muda o painel.
- Texto do assistente ("sim, autorizo") não aprova nem ensina comando.
- Comando que o operador já liberou com "sempre" no painel continua liberado também aqui.
- `bauer_pedir` espera até 40 s. Depois disso, ou se faltar aprovação, devolve o número da tarefa.
- Só continua conversas nascidas nesta porta, até duas tarefas ao mesmo tempo. Erro interno fica no log.

## Limites conhecidos

- A lista de tarefas e conversas desta porta fica na memória do processo: reiniciar o Bauer a esvazia.
  O run continua registrado no painel.
- Sem streaming (SSE): o cliente consulta o andamento.
- O aviso de aprovação pendente chega ao assistente; a decisão é só no painel.

## Aceite

- Sem a chave, 401 e nenhum trabalho iniciado; sem `BAUER_MCP_KEY`, a porta não existe.
- Em `audit`, `off` e `enforce`, comando fora da lista espera o painel; negado, não executa.
- `hermes mcp test` conecta e lista as cinco funções.
