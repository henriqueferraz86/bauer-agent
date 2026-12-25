# Arquitetura — Sprint 100

- `agno_turn.run_agno_round` é a única porta para um turno de conversa.
- `config_loader.config_do_turno` dá o config do turno. Sem arquivo, usa o provider e o modelo da sessão;
  arquivo inválido continua erro.
- `RuntimeSection._troca_motor_removido` traduz as chaves antigas antes da validação estrita.
- `agno_repetition.parada_por_repeticao` diz a quem repete turnos que a rodada foi encerrada pela proteção.
