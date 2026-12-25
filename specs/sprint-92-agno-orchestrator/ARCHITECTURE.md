# Arquitetura — Sprint 92

`AgentOrchestrator` recebe `bauer_config` e chama `run_agno_round` com um `run_id` e
um contexto por passo. O Agno não grava sessão nesse caminho.

Planejamento, síntese e passos sem ferramentas são chamadas avulsas ao provider, sem
laço: continuam no cliente do Bauer.

Correção junto: parada por kill-switch ou orçamento era tratada como falha comum e o
passo era repetido.
