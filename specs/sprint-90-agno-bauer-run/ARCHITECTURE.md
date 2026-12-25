# Arquitetura — Sprint 90

- **Dono do histórico:** o `ContextManager` do Bauer, que já comprime a conversa.
  `run_agno_round` manda tudo ao modelo (`history`) e grava de volta tools e
  resposta, inclusive de tentativa que falhou. O agente é `stateless`: gravar
  também na sessão do Agno repetiria a conversa inteira a cada rodada.
- **Status HTTP:** o evento `RunError` do Agno só traz texto (429, 503 e 400 chegam
  iguais, medido). `observe_model` guarda a exceção do modelo, e o adaptador
  devolve `status_code`, usado pela classificação de fallback que já existia.
- **Limites na rodada:** um `ExecutionControl` ativo é conferido a cada evento do
  Agno e antes de cada tool. `tool_timeout_cancels=False` mantém o comportamento da
  CLI: tool que estoura o próprio tempo devolve erro ao modelo, sem encerrar o run.
- **Custo por chamada:** antes o adaptador só informava o total, no evento final; um
  run que falhava não informava nada e várias chamadas contavam como uma. Agora cada
  chamada é informada ao terminar, com o custo do provider, e o teto de custo age no
  meio da rodada. Em Team segue o total do run, com soma de tokens se ele falhar.
- **Ctrl+C:** o Agno captura `KeyboardInterrupt` e devolve run cancelado; o comando
  traduz de volta para interrupção do usuário.

## Diferenças em relação ao motor nativo

- A chamada em voo no momento da falha ou do cancelamento não é contada.
- Não há repetição com espera antes do fallback além da feita pelo SDK do provider;
  sem fallback, o laço repete a rodada como já fazia.
- O teto de 150 por rodada conta tools, não chamadas ao modelo.
- Saem a deduplicação de chamadas idênticas e o alerta de repetição por rodada.
- Modelos sem function calling nativo deixam de executar tools.
