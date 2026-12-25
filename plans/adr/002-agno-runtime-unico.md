# ADR 002 — Agno como runtime único

**Status:** aceito, com condições
**Data:** 2026-12-25
**Substitui:** [ADR 001](001-bauer-native-fallback.md)
**Contexto:** plano 069, fase 0. Medido no Agno 3.3.6 com
`experiments/agno_fase0/probes.py` (modelo falso, sem rede) e fixado em
`tests/test_agno_runtime_contract.py`.

## Decisão

Seguir com a remoção do `bauer_native` e do Bauer Kernel. As três provas de
parada (1, 2 e 3) têm solução pela API pública do Agno, desde que as condições
abaixo sejam cumpridas. **Os padrões do Agno sozinhos não substituem o Kernel.**

O operador decidiu em 2026-12-25: policy, aprovações, orçamento e `ToolRouter`
ficam; cancelamento entre processos em SQLite; histórico antigo arquivado.

## Resultados

| # | Pergunta | Resposta |
|---|---|---|
| 1 | `pre_hook` impede a chamada ao LLM? | Sim, com `InputCheckError`. **Qualquer outra exceção é só logada e o modelo é chamado** (Agent, Team, síncrono, assíncrono e stream) |
| 2 | `post_hook` reprova o run? | Sim, com `OutputCheckError`: termina `ERROR`. Outra exceção termina `COMPLETED`. O texto já transmitido não volta, e `content` continua preenchido |
| 3 | Pausa por aprovação sobrevive a reinício? | Sim, aprovando ou recusando. Mas **dois processos aprovando juntos executaram a ação duas vezes** em 2 de 8 tentativas; com reivindicação atômica em SQLite, 0 de 8 |
| 4 | Um processo cancela o run de outro? | Não por padrão. Sim com gerenciador próprio via `set_cancellation_manager` |
| 4b | O cancelamento interrompe o laço de tools? | Sem stream, não: seguiu de 3 até 31 chamadas e só depois marcou `CANCELLED`. Com verificação em `tool_hooks`, parou na 4ª |
| 5 | O custo sobrevive? | Entre chamadas, sim. Cancelar no meio de um stream perde o uso da chamada em voo. Fechar o gerador (desconexão) **não deixa registro nenhum** |
| 6 | E se o processo morrer? | Sem `checkpoint`, nenhum registro. Com `checkpoint="tool-batch"`, fica `RUNNING` com as mensagens e parte do custo (330 de 440 tokens) |
| 7 | `Workflow` serve para trabalho sem LLM? | Não como fonte de status: função que lança exceção terminou `COMPLETED` |

O timeout de transporte não foi medido à parte. Ele cai no mesmo caso da
desconexão: o resultado depende de continuar lendo o gerador.

## Condições obrigatórias para as próximas fases

1. **Hooks falham fechados.** Todo hook de governança passa por um wrapper que
   converte qualquer exceção em `InputCheckError`/`OutputCheckError`. Hook cru
   em `pre_hooks`/`post_hooks` deve ser barrado por teste.
2. **Aprovação com reivindicação atômica** (pendente → decidida) antes de
   `continue_run`.
3. **Cancelamento em SQLite**, verificado também em `tool_hooks`.
4. **Desconexão e timeout cancelam e drenam** o gerador; nunca só `close()`.
5. **Registro do run aberto antes de chamar o Agno**, com `checkpoint="tool-batch"`,
   e rotina de recuperação para `RUNNING` órfão. É um registro, não uma máquina
   de estados.
6. **Custo oficial vem do `cost_meter`/`BudgetManager`**, não de `RunOutput.metrics`.
7. **Trabalho sem LLM** (consolidação de memória, cron) roda como função direta
   com registro de sucesso ou falha, sem `Workflow`.
8. **Fim de stream:** um run cancelado emitiu `RunCancelled` e depois
   `RunCompleted`. O consumidor não pode usar o último evento como desfecho.
9. **Agno fixado** na mesma faixa em `pyproject.toml` e Dockerfile. Subir a faixa
   exige os testes de contrato verdes.

O circuit breaker por executor vai para a camada de entrada, reaproveitando a
lógica atual, porque o Agno não mostrou equivalente.

## Consequências

- Some a reversão imediata pelo painel que a ADR 001 oferecia. A partir da fase
  6, voltar significa usar a imagem anterior.
- A camada `bauer/agno_runtime` será maior do que o plano supunha (condições 1 a
  6). Ela continua proibida de ter máquina de estados própria.
- Não coberto nesta fase: providers reais (fase 1), cancelamento em `Team` com
  membros e aprovação dentro de `Team`. Os dois últimos entram na fase 4.
