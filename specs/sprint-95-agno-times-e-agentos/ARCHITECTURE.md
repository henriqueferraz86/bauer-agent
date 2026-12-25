# Arquitetura — Sprint 95

- A delegação devolve um fluxo, não texto. `RepetitionGuard._stream` conta a chamada
  antes de consumir o fluxo e acrescenta o aviso no fim dele.
- `observe_model(on_call=...)` informa cada chamada concluída com o modelo de quem a fez.
  Só líder e membros usam; o agente sozinho continua informando pelos eventos.
- `RepetitionGuard.explain_stop` é um `post_hook`: grava o motivo na saída do Agno, que é
  o que o AgentOS mostra e guarda.

**Limite:** o uso de uma chamada interrompida não é informado pelo SDK.
