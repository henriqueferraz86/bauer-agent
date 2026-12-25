# Arquitetura — Sprint 96

- `run_agno_round` serve conversa e laço. `adapter_extra` leva os eventos do painel.
- O histórico do Agno não é usado nesses caminhos: o dono é a sessão do Bauer.
- `_turno_agno` do canal é `_turno_cru` com outro motor, então times, memória, avisos e
  persistência são os mesmos.
- O custo sai de cada chamada ao modelo (`observe_model`), também na interrompida quando
  o provider já informou o uso.
- `tests/turnos.py` troca o turno dos dois motores de uma vez.

**Limite:** o uso de uma chamada que falhou não é informado; o run fica com uso desconhecido.
