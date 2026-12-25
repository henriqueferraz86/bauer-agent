# Arquitetura — Sprint 97

- `agent_agno_turn.run_agno_cli_turn` tem o contrato de `_run_tool_loop_body`, que
  escolhe o motor. Chat, `/loop`, loop-skills, voz e replan do Kernel não mudam.
- `_fecha_turno` reúne o fim de turno dos dois motores: sessão, memória e nudge.
- O adaptador ganhou `tool_sink`, com argumentos e resultado, só para a tela. Os eventos
  publicados continuam sem esse conteúdo.
- `run_agno_round` comprime o histórico uma vez quando a janela do provider estoura e
  avisa a troca de provider por `on_fallback`.
