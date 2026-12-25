# Arquitetura — Sprint 91

- `core/runtime/agno_repetition.py`: `RepetitionGuard`, um `tool_hook` do Agno. Reusa
  os limites de `tool_dedup`, `tool_guardrails` e `tool_loop`, sem valores novos.
- `tool_loop.py`: detector de ciclo retirado de `agent.py`, que some na fase 6.
- `AgnoRuntimeAdapter._build_agent` instala o hook em todo agente com ferramentas:
  comandos, painel, canais, AgentOS e membros de Team.
- O encerramento usa `StopAgentRun`; o adaptador põe o motivo na resposta, porque o
  Agno termina o run sem texto.

## Diferenças para o motor nativo

- O reuso vale só para leitura conhecida (`tool_effects`). O nativo reusava tudo que
  não estivesse numa lista de exceções, e uma tool externa de escrita podia
  responder "feito" sem fazer.
- Leituras que mudam sozinhas (hora, página do navegador, Kanban) não são reusadas.

## Limites

- O estado é do run. Em `bauer run`, cada rodada recomeça a contagem.
- O líder de um Team não tem o hook, só os membros; o teto do Team continua valendo.
- No AgentOS o turno também para, mas o motivo aparece só no resultado da tool.
