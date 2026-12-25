# Arquitetura — Sprint 93

Os dois laços trocam só a função de turno: `run_agno_round`, dentro de `loop_control`,
que confere os limites a cada evento do Agno e a cada ferramenta.

A espera por falha passageira fica em `agno_turn` e vale para todos os seus chamadores.
Na rodada, o que já foi feito está no histórico e a repetição continua dali. No turno
único (`run_agno_turn`), só repete se nenhuma ferramenta executou.

O provider vem da rota escolhida, da troca feita no painel ou do config. O endereço do
cliente não serve: o login do ChatGPT seria lido como Ollama.
