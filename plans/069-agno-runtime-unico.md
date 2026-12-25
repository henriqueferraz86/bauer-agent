# Plano 069 — Agno como runtime único: remover o motor nativo e o Bauer Kernel

**Status:** CONCLUÍDO no código (sprints 94–101; ver [ADR 002](adr/002-agno-runtime-unico.md)).
Falta a atualização da produção.

**Prioridade:** P1

**Esforço total:** XXL, em 8 fases; cada fase é uma ou mais sprints com PR próprio

**Dependências:** sprints 35–40 (plano 062), já entregues

**Substitui:** a decisão do plano 062 de manter o Kernel e o `bauer_native`, e a
`plans/adr/001-bauer-native-fallback.md`

## Objetivo

Ao final, `bauer/core/kernel/` e o motor `bauer_native` não existem mais. O Agno
executa todos os turnos e é o dono do ciclo de vida do run: status, pausa,
continuação, cancelamento e persistência.

**O que não sai:** `ToolRouter`, `PolicyEngine`, `ApprovalManager`,
`BudgetManager` e o kill-switch. Eles não são o Kernel; o Kernel apenas os
chama. Passam a ser chamados por hooks do Agno. Removê-los daria ao modelo
acesso a shell, arquivos e `docker.sock` sem nenhum controle.

## Situação atual

Verificado em 2026-12-25, commit `82b929e`, Agno 3.3.6 na imagem.

### Quem já roda em Agno

| Caminho | Motor hoje |
|---|---|
| Chat web (`/chat`, `/stream`), `/v1/chat/completions` | Agno ou nativo, conforme o modo salvo |
| Telegram, mensagem comum | Agno ou nativo, por `telegram_default_adapter` |
| CLI interativa | Agno opcional; padrão nativo |
| `/loop` da web (`server.py`) | **só nativo** |
| `/loop` do Telegram (`telegram_loop.py`) | **só nativo** |
| `bauer run` (`run_cmd.py`) | **só nativo** |
| `bauer agent run-one` (`agent_cmd.py`) | **só nativo** |
| `orchestrator.py`, `tools/media.py`, benchmarks | **só nativo** |

Na Beelink, o modo web salvo é `agno` e `telegram_default_adapter` é `agno`, mas
`default_adapter` é `bauer_native`, assim como o padrão da CLI. O `runs.jsonl`
de produção tem 3 runs Agno concluídos contra 84 nativos: **há pouca evidência
de uso real do Agno**.

### Tamanho

- `core/kernel/`: 2.701 linhas. 19 arquivos fora dele o citam ou
  importam, entre eles
  `server*.py`, `channel_base.py`, `agent.py`, `telegram_loop.py`,
  `scheduler.py` e `tool_router.py`.
- 50 arquivos de teste/eval importam `core.kernel`; 116 importam `core.runtime`.
- Os próprios módulos `agno_workflows.py` e `agno_team_orchestrator.py` rodam
  dentro de `run_governed`: hoje o Agno depende do Kernel.

### Lacunas conhecidas do adapter Agno

- `_build_model` usa `OpenAIChat` para todo provider que não seja OpenAI OAuth.
  O provider `anthropic` precisa de modelo próprio ou de teste que prove que funciona.
- Provider vazio ou `local` cai em `OfflineAgnoModel`, que só ecoa o texto.
  Com runtime único, isso precisa virar erro claro.

## Para onde vai cada função do Kernel

"Existe" quer dizer que a API foi encontrada na versão instalada. O
comportamento **ainda não foi testado**; isso é a Fase 0.

| Função do Kernel | Destino | Situação |
|---|---|---|
| Estados do run | `RunStatus` + `runs_table` do `SqliteDb` | Existe |
| Kill-switch, policy e orçamento antes do LLM | `pre_hooks` | Existe; regras continuam do Bauer |
| Policy por ferramenta | `ToolRouter`, já usado pelo adapter | Pronto |
| Aprovação humana | `requires_confirmation`, `approvals_table`, `continue_run` | Existe; migrar painel e Telegram |
| Quality gates (tests, scope, secrets, diff, baseline, acceptance) | `post_hooks` | Existe; portar os 6 gates |
| Replan após gate reprovado | Laço na camada de entrada do Bauer | A escrever |
| Retry e fallback de modelo | `retries`, `fallback_models` | Existe |
| Circuit breaker por executor | Camada de entrada | Decidido: levar a lógica atual para a camada de entrada |
| Cancelamento | `cancel_run` | Existe só em memória ou Redis; **ver risco 1** |
| Limite de custo em dinheiro | `BudgetManager` via hooks | Agno não mostrou equivalente |
| Recuperação de run preso | Rotina de inicialização sobre o banco do Agno | A escrever |
| Trabalho sem LLM (consolidação de memória, cron) | Função direta com registro | Decidido: `Workflow` marca falha como `COMPLETED` |

## Arquitetura final

```text
CLI / web / OpenAI-compat / Telegram / loops / scheduler
                       |
          bauer/agno_runtime  (entrada única, camada fina)
                       |
   pre_hooks: kill-switch, policy, orçamento
   Agent / Team / Workflow do Agno  ->  tools via ToolRouter
   post_hooks: gates de qualidade, custo, auditoria
                       |
              SqliteDb do Agno (runs, sessões, aprovações)
```

`bauer/agno_runtime` só monta o Agent, liga os hooks e traduz eventos. **Se ele
ganhar máquina de estados própria, o Kernel foi recriado com outro nome e a
fase deve ser rejeitada na revisão.**

## Fases

**Regra de fechamento (operador, 2026-12-25).** Uma fase só fecha depois de registrar
o que deu errado, o que ficou sem cobertura, os bugs novos e as melhorias
necessárias. Cada item vira tarefa planejada, com aceite, dentro da fase seguinte.
O registro é feito ao longo da fase, para nada se perder até o fechamento.

### Fase 0 — Provas e ADR (M)

Antes de tudo, alinhar a versão do Agno entre `uv.lock` e Dockerfile (risco 4).
Depois, protótipos descartáveis, sem alterar produção. Cada um responde sim ou não:

1. `pre_hook` que levanta exceção impede de fato a chamada ao LLM, em `run` e em stream?
2. `post_hook` consegue reprovar um run para ele **não** terminar como `COMPLETED`?
   Em streaming, o texto já foi enviado; definir o que o usuário vê.
3. Um run `PAUSED` por aprovação continua após reiniciar o processo?
4. Um processo consegue cancelar o run de outro (gateway, serve e AgentOS são separados)?
5. O custo parcial sobrevive a cancelamento e a timeout?
6. Como fica um run cujo processo morreu no meio?

**Entrega:** ADR em `plans/adr/`, substituindo a 001, com as respostas e a decisão de seguir ou não.
**STOP:** se 1, 2 ou 3 falhar sem solução pela API pública do Agno, voltar ao operador.

**Resultado (2026-12-25):** seguir, com as nove condições da
[ADR 002](adr/002-agno-runtime-unico.md). Elas são requisito das fases 2, 4 e 5.

### Fase 1 — Paridade de providers (M)

- Testar cada provider em uso com chat, tool call e stream; corrigir `anthropic`.
- Trocar o eco silencioso do `OfflineAgnoModel` por erro fora dos testes.
- Modelos locais sem tool calling nativo: definir suporte ou recusa explícita.

**Aceite:** tabela provider × recurso publicada; nenhum provider configurado cai em eco.

**Resultado (2026-12-25):** concluída na sprint 87; tabela em
`specs/sprint-87-agno-provider-parity/ARCHITECTURE.md`. Modelos que só escrevem a
chamada de tool como texto (phi4-mini, qwen2.5-coder:3b) são recusados.
Mudou na sprint 92: a chamada escrita como texto passou a ser recuperada quando é
inteira e de uma tool disponível; só o resto continua recusado.

### Fase 2 — Levar os caminhos só nativos para o Agno (L)

Um PR por caminho, do menor para o maior risco: benchmarks e `tools/media.py` →
`agent run-one` → `bauer run` → `orchestrator.py` → `/loop` da web → `/loop` do
Telegram. O Kernel ainda envolve tudo nesta fase.

**Andamento:** benchmark migrado na sprint 88, `agent run-one` na 89 e
`bauer run` na 90, `orchestrator.py` na 92 e os dois `/loop` na 93. `tools/media.py` não usa o laço
nativo (só chamadas avulsas ao provider) e sai desta lista.

A proteção contra repetição foi construída como `tool_hook` do Agno na sprint 91,
por decisão do operador, em vez de portar o laço antigo. Vale para todos os caminhos.

**Aceite:** os loops preservam limites de tempo, custo e rodadas, o veredito
`RESULTADO:` e o cancelamento.

**Registro da fase (fechada na sprint 93)**

Deu errado e já foi corrigido:

- O evento de erro do Agno perde o status HTTP, o que desligaria o fallback de provider.
- Run que falhava não contava custo, e várias chamadas contavam como uma.
- Chave de API da OpenAI era tratada como login do ChatGPT. **Segue em produção até a
  próxima atualização da imagem.**
- Timeout de uma tool cancelava o run inteiro quando havia limites ativos.
- Só com modelo real apareceu: depois de uma rodada com ferramentas e texto, o laço
  chamava o modelo sem mensagem nova e recebia resposta vazia. Vale para todos os laços.
- Cada recusa comum de ferramenta imprimia um rastro inteiro de erro no terminal.
- O deepseek-chat às vezes escreve a chamada de ferramenta como texto. O Agno a aceitava
  como resposta, e o orquestrador concluiu "com sucesso" gravando o valor errado.
- Com o provider sobrecarregado, o Agno desistia na hora, sem a espera do motor antigo.
  Atingia todos os caminhos já migrados; só apareceu ao migrar o `/loop` da web.
- Chamada ao modelo que falhava não entrava na contagem do run.
- O servidor confunde o login do ChatGPT com Ollama ao olhar o endereço do cliente. O
  `/loop` passou a usar o provider do config; o painel ainda usa a leitura errada.
- A resposta final vinha misturada com a narração entre ferramentas.
- O reuso de resultados antigo podia responder "feito" por uma tool externa sem executá-la.

O que ficou em aberto está em "Herdado da fase 2", na fase 3.

### Fase 3 — Agno como padrão e período de observação (S + uso real)

**Herdado da fase 2** (resolver antes de trocar os padrões)

| Tarefa | Tipo | Aceite |
|---|---|---|
| `mini-api` com o deepseek-chat: o motor conclui, mas o modelo nem sempre roda `pytest` nem usa a raiz | cobertura | comparar com outro modelo configurado antes de culpar o motor |
| Repetir os testes reais com outros modelos além do deepseek-chat | cobertura | todo modelo configurado conclui a mesma tarefa com tools |
| Recuperação de chamada escrita como texto só foi vista em teste automatizado | cobertura | observada com modelo real que escreve a chamada no texto |
| Uso da chamada em voo quando há cancelamento ou falha | limite do SDK | valor obtido do provider, ou limite documentado no painel |

**Andamento:** a sprint 94 resolveu a espera por provider em todos os caminhos, o
provider do boot, o `orchestrate` sem terminal e o cenário `mini-api`. A sprint 95
resolveu os times (repetição, custo, falha por erro de ferramenta), o motivo da parada
no AgentOS e a causa real do teste instável: uma thread de outro teste com o mesmo id.

A sprint 96 levou painel, `/v1` e canais ao turno comum (`run_agno_round`) e trocou o
padrão deles. O caminho antigo perdia histórico, provider reserva e times por texto. A
CLI tinha o mesmo problema e trocou de padrão na sprint 97.

Comparação na CLI (deepseek-chat, mesma conversa de dois turnos com ferramenta): mesma
resposta, 9 s no Agno e 10 s no nativo. Só o Agno registrou chamadas e custo no run.

**Outros modelos** (criar função e teste, rodar `pytest`): concluíram claude-haiku-5.5,
gemini-3.8-flash, gpt-4o-mini, qwen3-coder, minimax-m2.5, mistral-small-2603 e
deepseek-chat. Com `tools.shell_enabled: false`, que é o padrão, os melhores avisam que
não puderam rodar o teste e o `bauer run` termina em `objetivo_pendente`, como deve ser.

**Decisão:** não contar repetição entre rodadas de um laço. Rodar o mesmo teste a cada
rodada é uso normal, e o laço já tem limite de rodadas, tempo e custo.

- `default_adapter`, `cli_default_adapter` e `telegram_default_adapter` = `agno`.
- Nativo continua disponível por config, só para reversão.
- Comparar custo, latência, falhas e cancelamentos com a linha de base.

**Pré-requisito:** bot do Telegram funcionando (hoje o token é recusado com 401).
**Aceite:** o operador aprova com base em uso real em todos os canais.

### Fase 4 — Governança em hooks do Agno (L)

**Herdado da fase 3**

| Tarefa | Tipo | Aceite |
|---|---|---|
| llama-3.1-8b declarou "concluída" sem usar ferramenta nem criar arquivo, e o `bauer run` aceitou | bug | **parcial (98):** o modelo é avisado de que nada foi feito. Ele ainda se declara pronto depois de ferramentas que falharam; só um gate de testes ou contrato de tarefa pega isso |
| `bauer run` não avisa que o terminal está desligado | melhoria | **feito (98)** |
| `mini-api` do benchmark reprovava com qualquer modelo | bug | **feito (98):** o benchmark montava o router sem terminal; passou com claude-haiku-5.5 |
| Mensagem real pelo Telegram e voz com microfone | cobertura | operador testa; o token do bot está recusado |
| Uso da chamada em voo quando há cancelamento ou falha | limite do SDK | documentado no painel |

- Criar `bauer/agno_runtime` com os hooks da tabela acima.
- Portar os 6 gates reaproveitando a lógica de `core/kernel/gates/`.
- Rodar os cenários de governança contra os dois lados: mesma entrada, mesmo desfecho.
- Substituir `test_arquitetura_custodia_kernel.py` por uma trava equivalente:
  só `agno_runtime` pode chamar `Agent.run`, `Team.run` ou `Workflow.run`.

**Aceite:** kill-switch, policy negada, aprovação, orçamento estourado e gate
reprovado têm o mesmo resultado com e sem o Kernel.

**Resultado (2026-12-25):** sprint 98. Dezessete cenários rodam contra o Kernel e contra
`agno_runtime.Governance` e terminam iguais (status, erro, custo, orçamento, aprovações, eventos).
Dois desvios do desenho:

- **Gates ficam na camada de entrada, não em `post_hooks`.** Um run pode ter várias
  chamadas a `Agent.run`; reprovar uma rodada intermediária impediria o agente de corrigir.
- **Policy e orçamento ficam na admissão.** Em `pre_hooks` eles reservariam orçamento e
  pediriam aprovação a cada rodada. O `pre_hook` cuida do kill-switch.

Não foram portados, por não terem uso fora do próprio Kernel: pausa, troca de executor
(o fallback de modelo é do `run_agno_round`), circuit breaker por executor e estados
intermediários. O `test_arquitetura_custodia_kernel.py` sai junto com o Kernel, na fase 7.

### Fase 5 — Tirar o Kernel dos chamadores (L)

**Herdado da fase 4**

| Tarefa | Tipo | Aceite |
|---|---|---|
| O Kernel executa um run cancelado durante a checagem de policy | bug | some com a troca; teste já existe na `Governance` |
| AgentOS não passa o estado do Bauer ao adaptador, então o kill-switch não o alcança | lacuna | kill-switch ligado impede run pelo AgentOS |
| `bauer benchmark` não tem limite de tempo nem de custo | melhoria | o cenário respeita os limites de `loop:` |
| Painel usa os estados `planning`/`evaluating`? | verificação | telas conferidas sem os estados intermediários |
| Mensagem real pelo Telegram e voz com microfone | cobertura | operador testa; o token do bot está recusado |

Um PR por grupo, cada um reversível: comandos CLI → scheduler e consolidação de
memória → workflows e teams → web e OpenAI-compat → canais e Telegram →
`tool_router.py`, `desktop_api.py` e observabilidade.

- Painel, `bauer runs` e auditoria passam a ler os runs do banco do Agno.
- Histórico antigo (`runtime_state.sqlite3`, cerca de 15 mil registros, e os
  `.jsonl`) fica arquivado em modo leitura; não é convertido.
- Aprovações pendentes são resolvidas ou expiradas antes da troca.

**Aceite:** nenhum import de `core.kernel` fora de `core/kernel/` e dos seus testes.

**Resultado (sprint 99):** aceite cumprido, com um desvio: o registro de runs continua no banco do Bauer, e o
do Agno guarda só as sessões. O histórico antigo fica no mesmo lugar e não precisou ser arquivado.
A troca foi em um PR só, para não haver dois donos do mesmo run.

### Fase 6 — Remover o motor nativo (M)

**Herdado da fase 5**

| Tarefa | Tipo | Aceite |
|---|---|---|
| `RunManager`, `agent_spec` e o agendador ainda têm `bauer_native` como padrão | lacuna | padrão `agno` em todos |
| Tarefa agendada guardada com `bauer_native` | migração | roda pelo Agno depois da remoção, com aviso |
| llama-3.1-8b declara conclusão depois de teste reprovado | limitação | documentada em modelos suportados |
| Mensagem real pelo Telegram e voz com microfone | cobertura | operador testa; o token do bot está recusado |

Apagar `adapters/bauer_native.py`, `agent_native_turn.py`,
`agent_native_interactive.py`, `run_one_turn*` e as opções `bauer_native` de
config, painel e `decision_router`. Antes de apagar clientes de provider,
conferir quem mais usa: o adapter Agno, por exemplo, depende do `chatgpt_backend.py`.

**Resultado (sprint 100).** Motor removido, com `bauer_native` aceito só na leitura do config e no
nome do adapter. O protocolo de tools por texto ("bridge") saiu do prompt junto.

O que deu errado e foi corrigido:

- O `/loop` não parava quando a proteção contra repetição encerrava a rodada (vinha da fase 3).
- O teto somado de falhas não valia entre rodadas da CLI.
- O `/loop` da CLI fechava trabalho pronto como "resposta vazia": a correção da sprint 91 só tinha ido para o
  laço do painel. Apareceu no teste com modelo real.
- `/stream` ficou importando um nome apagado, e o mypy não acusa corpo de função sem anotação. Há um teste
  que resolve todos os imports internos.

### Fase 7 — Remover o Kernel (M)

**Herdado da fase 6**

| Tarefa | Tipo | Aceite |
|---|---|---|
| `bauer daemon` importa `kanban_db.get_next_ready_task`, que não existe: nunca pega tarefa do quadro | bug antigo | operador decide: ligar faz o daemon executar tarefas sozinho |
| `create_app(fallback_clients=)` e `_fallback_clients` dos canais não têm mais efeito: os reservas vêm do config | limpeza | parâmetro removido |
| `runtime.cli_default_adapter` não tem mais efeito | limpeza | sai junto com `kernel:` |
| Modelo pequeno que mistura prosa e chamada escrita não executa a chamada | limitação | documentada |
| Mensagem real pelo Telegram, voz com microfone e modelos do Ollama local | cobertura | operador testa |

- Apagar `core/kernel/` e `bauer kernel`; atualizar `AGENTS.md`, README e o harness.
- **Config:** as seções são estritas, então apagar `kernel:` ou
  `runtime.adapters.bauer_native` do schema impediria instalações existentes de
  subir. O `config.yaml` da Beelink tem a segunda. Aceitar e ignorar com aviso
  por uma versão, e remover via `bauer update`.
- Publicar como versão com quebra de compatibilidade.

**Aceite:** `grep -rE "core\.kernel|bauer_native" bauer/` só encontra o aviso de
config obsoleta; suíte completa verde em Linux e Windows.

**Resultado (sprint 101).** `core/kernel/` e `bauer kernel` não existem mais. Aprovar, negar e cancelar ficaram em
`bauer runs`. Os desfechos do Kernel nos cenários de governança foram gravados antes da remoção, e a suíte ainda os
confere.

Mudou em relação ao planejado: a seção `kernel:` **não** é ignorada. Ela guarda ajustes que a governança usa
(`enabled`, gates, retries), e trocar o nome quebraria configs sem ganho. Só a chave sem efeito,
`kernel.fallback_adapters`, é aceita com aviso.

Defeito achado e corrigido: em `--local`, o Agno ignorava `model.fallback_models_local`.

Fica para o operador:

| Tarefa | Por quê |
|---|---|
| Atualizar a produção | troca de motor com quebra de comandos |
| Publicar a versão | a quebra pede número novo e tag |
| Mensagem real pelo Telegram | o token do bot está recusado |
| Voz com microfone e modelos do Ollama local | exigem o equipamento |
| `bauer daemon` nunca pega tarefa do quadro | corrigir faz o daemon executar tarefas sozinho |

## Riscos

1. **Cancelamento entre processos.** O Agno instalado traz gerenciador em memória
   e Redis. Em memória, `/cancelar` só alcança runs do mesmo processo. Opções:
   gerenciador próprio em SQLite sobre a classe base, ou adotar Redis.
2. **Perda silenciosa de governança.** O Kernel virou padrão porque projetos
   rodavam sem controle sem ninguém notar. A trava da Fase 4 existe para isso.
3. **"Terminou" virar "cumpriu".** Sem gates equivalentes, voltam os falsos
   sucessos corrigidos na sprint 82.
4. **Testes e produção usam versões diferentes do Agno.** O `uv.lock` fixa a
   3.0.10; o Dockerfile instala `agno[os]>=1.7` e a imagem atual tem a 3.3.6.
   Alinhar as duas é a primeira tarefa da Fase 0: sem isso, a suíte valida uma
   versão que não é a que roda.
5. **Conflito com trabalho em andamento.** `server.py`, `agent.py` e
   `channel_base.py` mudam muito; evitar sprints paralelas neles nas fases 2 e 5.

## Reversão

- Fases 1–3: por config, sem código.
- Fases 4–5: reverter o PR do grupo.
- Fases 6–7: voltar para a imagem anterior e restaurar o backup dos volumes.
  Manter a última imagem com Kernel guardada; a da sprint 84 foi apagada e não
  pôde ser reutilizada.

## O que não fazer

Desligar com `kernel.enabled: false` como atalho. Isso executa direto, sem
kill-switch central, policy prévia, registro de run nem gates, e não aproxima o
código do objetivo.

## Validação por fase

`uv sync --frozen --extra dev`, suíte completa, Ruff bloqueante e mypy, como no
`AGENTS.md`. Testes com provider real ficam fora da suíte e são registrados como
validação manual. Cada sprint tem `SPEC.md`, `ARCHITECTURE.md` e `BACKLOG.md`.

## Decisões do operador

As três recomendações foram aprovadas em 2026-12-25.

1. Confirmar que policy, aprovações, orçamento e `ToolRouter` ficam (recomendado).
2. Cancelamento entre processos: SQLite próprio (recomendado, sem serviço novo) ou Redis.
3. Histórico antigo: arquivar em leitura (recomendado) ou converter para o Agno.
