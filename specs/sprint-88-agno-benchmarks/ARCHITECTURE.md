# Arquitetura — Sprint 88

`run_agno_turn` tem o mesmo contrato de `run_one_turn`: recebe contexto e
`ToolRouter`, devolve `(resposta, tool_log)`. Não abre nem fecha `Run`; quem chama
continua dono do ciclo de vida.

- Instruções (`system`) e tarefa (`user`) seguem separadas, preservando a
  distinção entre instrução e conteúdo feita pelo `ContextBuilder`.
- Contexto com turnos anteriores é recusado, porque o adaptador o achataria em
  uma mensagem só. Os caminhos com histórico precisam resolver isso antes de migrar.
- Cancelamento sobe como `ProviderRetryInterrupted`; outra falha, como `RuntimeError`.

O benchmark passa a usar sempre Agno, sem ler `runtime.default_adapter`. Antes ele
gravava esse valor no run, mas executava no motor nativo de qualquer forma.

Os scores passam a medir outro motor: não são comparáveis com os anteriores.
