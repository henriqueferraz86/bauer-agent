# Changelog

Todas as mudanças notáveis são documentadas aqui.
Segue [Keep a Changelog](https://keepachangelog.com/pt-BR/1.0.0/) e [SemVer](https://semver.org/lang/pt-BR/).

## [Unreleased]

### Criar, editar e excluir cards pelo quadro (sprint 118, plano 071, etapa 2)

- **Autopilot pelo painel (sprint 122, plano 071 etapa 6):** em Projetos dá para ligar o autopilot com meta, modelos e limites, acompanhar, parar e revisar arquivo por arquivo, com Aplicar e Descartar. Se a pasta do projeto mudou desde a cópia, o painel avisa em vez de sobrescrever.
- **Autopilot: parada e recuperação (sprint 121, plano 071 etapa 5):** parar, bloqueio geral ou queda encerram o container e guardam o trabalho parcial; há limite de disco; a reserva responde direto com o principal fora do ar. Em todos os agentes, ciclos de ações repetidas são cortados mais cedo.
- **Kanban: modo automático e conferência (sprint 120, plano 071 etapa 4):** desligado por padrão; executa os cards de "Pronta" com limites por dia, e outro agente confere o resultado antes de "Concluída". Parar e limites valem com o modelo sem responder.
- **Kanban: arrastar chama o agente (sprint 119, plano 071 etapa 3):** um card por vez em cada projeto, com fila, parada, aprovação pelo card, limites e retomada depois de falha do modelo ou reinício.
- Novo card, edição, comentário e exclusão com lixeira recuperável. Card novo nasce em "A fazer".
- Se o card mudou enquanto era editado, o painel avisa em vez de sobrescrever. Card em execução é protegido.
- Botão "Detalhar": um agente lê o projeto, só com leitura, e acrescenta passos, critério de pronto e dúvidas.
- Corrigido: descrição com linha parecida com campo do quadro sumia ou virava outro card, e o número de um
  card novo podia repetir o de um existente quando faltava algum na sequência.

### Kanban vivo e cards que abrem (sprint 117, plano 071, etapa 1)

- O quadro se atualiza sozinho, mostra a hora da última atualização e avisa quando não consegue, em vez de
  ficar velho ou vazio sem dizer nada.
- Card abre com descrição, comentários, histórico, execuções e último erro. Dá para escolher o projeto.
- Telas abertas do painel não consomem mais a cota de acessos dos pedidos do usuário.

### Retomada após reinício e atividade visível (sprint 116)

- Pedido do chat cortado por um reinício do Bauer é fechado, avisado na conversa com o que já foi feito e
  retomado sozinho uma vez.
- O chat mostra a última ação e há quanto tempo, e diferencia trabalhando, esperando aprovação, sem sinal e
  sem conexão.
- `bauer runtime wait-idle` espera os pedidos em andamento antes de atualizar.
- Teste do Daemon espera mais no Windows do CI, que às vezes leva mais de 20 s para abrir um worker.

### Autopilot dentro do container (sprint 115, plano 070, fase 1)

- `bauer autopilot run` trabalha uma meta em uma cópia do projeto, em container isolado, e guarda o que
  mudou para revisão. A pasta original não é alterada. `list` e `show` mostram as execuções.
- Usa a assinatura do ChatGPT ou o OpenRouter pelo porteiro, com limite de tempo, pedidos, tokens e custo,
  e reserva opcional. O container não recebe login nem chave.
- Sem isolamento disponível, não liga. Nada disso roda sozinho.

### Tarefas agendadas (sprint 114)

- Nova aba em Autonomia contínua: o que está agendado, projeto ou "sem projeto", próxima execução,
  últimas execuções com sucesso, falha e motivo, e botões de rodar agora, pausar e excluir.
- `bauer serve` passa a executar as tarefas no horário, uma vez cada. Hora perdida por mais de uma hora é
  registrada, não repetida; cinco falhas seguidas pausam a tarefa.
- No chat, `cronjob` com `prompt` cria a mesma tarefa que a tela mostra. Job de comando continua manual.
- Ninguém aprova nada pela tarefa: ação sensível espera a decisão no painel.
- `BAUER_TIMEZONE` define o fuso dos horários pedidos no chat; sem ele vale UTC.
- A resposta de `/chat` informa o modelo que atendeu, não o padrão.

### Modelo automático e modelo por agente (sprint 113)

- "Automático por complexidade" em Modelos: cada pedido usa o modelo do seu nível
  (`model.profiles` + `model.router_enabled`). Escolher um modelo à mão desliga o automático.
- Modelo por agente em Agents, com a assinatura do ChatGPT ou qualquer provedor configurado. Agente no
  automático segue o chat; antes, times e tarefas delegadas usavam o modelo padrão do `config.yaml`.
- O chat mostra o modelo que atendeu, inclusive quando a reserva (`model.fallback_models`) assume.
- Falta de chave é avisada ao escolher o modelo; credencial recusada e limite de uso aparecem no chat.
- O login do ChatGPT é renovado antes do turno, para não cair na reserva paga por login vencido.

### Claude Code removido (sprint 112)

- Saem o login em Configurações, a ferramenta `claude_code` e a instalação na imagem (sprint 107).
  Modelos Claude continuam disponíveis no chat por OpenRouter ou por chave da API da Anthropic.

### Bauer Agent como servidor MCP (sprint 111)

- Outro assistente, como o Bauer Voice pelo Hermes, pode pedir tarefas, ver o andamento, parar e
  consultar projetos e o quadro. Porta e chave próprias (`BAUER_MCP_KEY`); sem a chave, não sobe.
- Quem chama por MCP não aprova nada: ação sensível espera a decisão no painel, mesmo com
  `BAUER_SERVE_POLICY=audit`, e um "sim" em texto não vale como aceite.

### Autopilot isolado: base e prova (sprint 110, plano 070, fase 0)

- Novo porteiro de modelos (`bauer.autopilot_gate`): o container do autopilot usa ChatGPT e
  OpenRouter sem receber login nem chave, com limite de pedidos, tokens, custo e tempo.
- Internet só por HTTPS e só para endereços públicos; rede da casa, VPN, host e outros containers
  ficam fora de alcance, sem mudar o firewall da máquina.
- `scripts/check_autopilot_isolation.py` tenta escapar do container e relata o que conseguiu.
- Nada disso está ligado ao autopilot ainda; ele continua desligado.

### Catálogo do Agno enxuto e Finanças no chat (Sprint 109)

- 53 itens que repetem o Bauer ou são peças internas do Agno saem da tela. Continuam
  recusados se alguém os citar; `bauer tools capabilities` ainda mostra o motivo.
- 15 itens com uso próprio (coleta de sites, código remoto, BigQuery, Redshift, Neo4j,
  Docling, MoviePy, AWS) passam de incompatíveis a bloqueados, com o que falta adaptar.
- **Finanças**, só leitura: cotações, histórico, balanços e notícias pelo Yahoo Finance.
  O chat recebe as consultas quando a imagem é montada com `YFINANCE_VERSION`.

### CI mais rápido (Sprint 108)

- Os testes do Windows rodam em quatro partes simultâneas, a cobertura sai da própria
  rodada do Linux, e um envio novo na PR cancela a rodada anterior. Nenhum teste saiu.
- O app para Mac deixa de ser montado nas PRs e nas versões publicadas: não é um alvo do
  Bauer, e a fila de máquinas Mac do GitHub atrasava os merges.

### Claude Code oficial no Bauer (Sprint 107)

- Configurações ganhou o cartão **Claude Code**: abre o login da Anthropic no navegador e
  repassa o código ao Claude Code instalado no servidor. O Bauer não lê nem guarda a
  credencial.
- Conectado, o agente ganha a ferramenta `claude_code`, que entrega uma tarefa de leitura
  sobre a pasta de trabalho. Pede aprovação, não edita nem roda comandos, não lê `.env` e
  para com o botão de parar.
- A imagem só traz o Claude Code quando montada com `CLAUDE_CODE_VERSION`.

### Respostas longas faladas por inteiro (Sprint 106)

- Resposta com mais de 4.096 caracteres era recusada pela síntese, e o painel a lia com a
  voz do navegador. Agora o painel a fala em partes, com a voz configurada, e o som começa
  antes. Se uma parte falhar, ele avisa em vez de trocar de voz no meio.
- Clicar no microfone interrompe a fala do Bauer.

### Modelos gratuitos do OpenCode Zen (Sprint 105)

- A lista de modelos gratuitos usava nomes que saíram do ar, inclusive o recomendado.
  O teste semanal com provedor real agora confere a lista com o catálogo do provedor.

### Voz da Inworld (Sprint 104)

- `BAUER_TTS_PROVIDER=inworld` e `STT_PROVIDER=inworld` usam as vozes e a transcrição da
  Inworld, as mesmas do Bauer Voice, com `INWORLD_API_KEY`. O texto e o áudio vão para a
  Inworld, então o modo `auto` não a escolhe e `--local` a recusa.

### Fixed

- `TASKS.md` é gravado numa troca única e sob a trava do dispatcher: quem lia durante a gravação via o quadro vazio, e tarefas criadas ao mesmo tempo podiam sumir ou repetir o número.

### Metas do autopilot executam, com teto e botão de parada (Sprint 103)

- **Mudança de comportamento:** toda meta do autopilot falhava, porque o despachante
  passava ao `orchestrate run` opções que ele não tem. Agora cada passo roda em
  `bauer run`, com o saldo da meta como teto de custo, tempo e ferramentas. O autopilot
  continua desligado por padrão; antes de ligar, defina os tetos em `autopilot:`.
- O kill-switch ligado no painel, na CLI ou no workspace para o autopilot e o
  `bauer daemon`, inclusive a tarefa em andamento.
- O agente não consegue mais marcar a própria meta como concluída; só a prova dos
  quality gates fecha o passo.
- O worker em segundo plano do `bauer dispatch` usa o mesmo quadro, `BAUER_HOME` e
  `OLLAMA_HOST` do despachante. Com o quadro SQLite ele podia abrir o Markdown, não
  reconhecer a meta e concluir a tarefa no lugar errado.

### O `bauer daemon` executa tarefas (Sprint 102)

- **Mudança de comportamento:** o `bauer daemon` nunca pegava tarefas, porque
  chamava funções que não existem e escondia o erro. Agora ele executa sozinho as
  tarefas **marcadas como prontas** no quadro do workspace. `TODO` não é tocada, nem
  quando o quadro SQLite a promove a `READY` por conta própria.
- Cada tarefa roda em um `bauer run` próprio, com uma fatia do orçamento do daemon.
  Sem medição de custo confiável, o teto da tarefa é cobrado inteiro.
- Tarefa que falha volta para nova tentativa ou vira `FAILED`. Saiu o caminho que a
  marcaria como concluída sem executar nada.
- Tarefa cancelada durante a execução não vira mais `DONE`; vale também para o
  `bauer dispatch`.
- `daemon start` e `daemon service install` ganharam `--workspace`, `--config` e
  `--models`. `--board` passa a ser opcional e `--profile` não tem efeito. Serviço já
  instalado precisa ser reinstalado.
- `bauer run` grava a auditoria das ferramentas em `<workspace>/memory/runtime`, junto
  do run. Ia para uma pasta ao lado do workspace, perdida ao recriar o container.
- A tela do `bauer run` diz "governança ativa" no lugar de "Kernel ativo".

### O Kernel saiu (Sprint 101, plano 069 fase 7)

- **Quebra:** saíram `bauer/core/kernel` e o comando `bauer kernel`. No lugar dele:

  | Antes | Agora |
  |---|---|
  | `bauer kernel run` | `bauer run` |
  | `bauer kernel approve`, `deny` | `bauer runs approve`, `bauer runs deny` |
  | `bauer kernel cancel` | `bauer runs cancel` |
  | `bauer kernel recover` | `bauer runtime recover` |
  | `bauer kernel resume` | sem substituto: aprovar já continua o run |

- A seção `kernel:` do config continua valendo: é ela que liga e ajusta a governança. `kernel.fallback_adapters` e
  `runtime.cli_default_adapter` perderam o efeito e são aceitas com aviso.
- `bauer runs cancel` fecha a aprovação pendente e libera a reserva de orçamento do run; `bauer runtime recover`
  também libera a reserva.
- **Corrigido:** em `--local`, painel, canais e `/loop` usam `model.fallback_models_local` como reserva. Desde a
  troca de motor, liam a lista geral e só descartavam os provedores de nuvem no painel.
- Removidos `create_app(fallback_clients=)` e `bauer/circuit_breaker.py`, que só o Kernel usava.

### O motor nativo saiu (Sprint 100, plano 069 fase 6)

- **Quebra:** só existe o motor Agno. Saíram `run_one_turn`, `run_one_turn_with_fallback`, o adapter
  `bauer_native`, a escolha de motor no painel (`POST /api/runtime/mode`) e `bauer runtime use bauer_native`.
- Config com `bauer_native` continua subindo: roda pelo Agno e avisa uma vez quais chaves apagar. Tarefa
  agendada e ficha de agente que pedem `bauer_native` também rodam pelo Agno.
- **Quebra:** modelos sem suporte a tools pela API não usam mais ferramentas por JSON no texto. O `bauer doctor`
  avisa quando o modelo não declara suporte. Uma resposta que é só a chamada escrita ainda é executada.
- **Corrigido:** quando a proteção contra repetição encerrava uma rodada, o `/loop` abria outra, sem fim. Agora
  o da CLI para na hora; o do painel, do Telegram e do `bauer run` para na segunda rodada seguida.
- **Corrigido:** o `/loop` da CLI pede confirmação também depois de uma rodada com ferramentas. Sem isso, um
  trabalho pronto podia fechar como "resposta vazia persistente".
- **Corrigido:** o teto somado de falhas de ferramenta volta a valer entre as rodadas do `/loop` da CLI.
- A CLI volta a avisar quando comprime a conversa para caber na janela do modelo.


### Ninguém mais usa o Kernel (Sprint 99, plano 069 fase 5)

- CLI, serve, `/v1`, canais, Telegram, agendador, equipes, workflows e painel usam `bauer.agno_runtime`.
- **Quebra:** saíram `bauer kernel pause`, `bauer kernel health` e a opção `--adapter` de `bauer kernel run`.
  Um turno do Agno não pausa no meio; para checar o runtime, use `bauer runtime`.
- `bauer kernel run` e `bauer kernel approve` executam pelo Agno.
- Um run novo passa por criado, na fila, executando e desfecho. A validação aparece como evento, não como
  estado. Runs antigos continuam legíveis no painel e em `bauer runs`.
- **Corrigido:** o kill-switch não alcançava AgentOS nem, no meio do trabalho, equipes e agendador.
- **Corrigido:** cancelar uma equipe, ou estourar o prazo de uma tarefa agendada, interrompe o Agno.
- `bauer benchmark` respeita os limites de `loop:` em cada cenário.
- **Corrigido:** o time que acompanha o Bauer não montava pela CLI nem pelo painel, por falta de `web_search`.
- **Corrigido:** agendador, equipes e `bauer kernel run` registram o custo e as chamadas do modelo pelo Agno.

### Governança pelo Agno (Sprint 98, plano 069 fase 4)

- Novo pacote `bauer/agno_runtime`: admissão, aprovação, orçamento, gates e fechamento do
  run sem máquina de estados. Ainda não é usado pelos comandos; isso é a fase 5.
- O kill-switch passa a valer antes de cada chamada ao Agno, inclusive com
  `kernel.enabled: false`. Nesse modo, `/chat` responde 503.
- Cancelar um run em outro processo agora interrompe o que está rodando.
- Hook de governança que quebra bloqueia o run, em vez de só aparecer no log.
- Gates de qualidade mudaram de `core/kernel/gates` para `agno_runtime/gates`.
- `bauer benchmark` respeita `tools.shell_enabled`: cenários que pedem `pytest`
  reprovavam com qualquer modelo.
- `bauer run` avisa quando o terminal está desligado, e lembra o modelo de que nada foi
  feito quando ele se diz pronto sem ter usado ferramentas.


### Sprint 97 — chat interativo da CLI pelo Agno

- `bauer agent` e o `/loop` dele rodam pelo Agno por padrão, com o histórico, as
  ferramentas, o modelo escolhido, a voz e o provider reserva da sessão. Para voltar:
  `runtime.cli_default_adapter: bauer_native`.
- O run de cada turno da CLI registra chamadas ao modelo e custo; antes ficavam vazios. O
  custo da sessão soma todas as chamadas, não só a última do turno.
- Correção: conversa maior que a janela do provider é comprimida e reenviada em todos os
  caminhos do Agno.
- Correção: depois de trocar para o provider reserva, a CLI mandava a ele o modelo antigo.
- Correção: `/loop` e o limite de ferramentas ignoravam o `--config` da sessão.
- Correção: a linha de cada ferramenta mostrava marcações como `[dim]` na tela.

### Sprint 96 — painel, `/v1` e canais no turno comum do Agno, agora padrão

- Agno passa a ser o padrão do painel, do `/v1/chat/completions` e do Telegram. Para
  voltar: `runtime.telegram_default_adapter: bauer_native`, ou a chave no painel.
- Esses caminhos usam o mesmo turno de `bauer run` e `/loop`: o histórico é o da sessão
  do Bauer, e o provider reserva (`model.fallback_models`) entra quando o principal falha.
- Correção: no Telegram pelo Agno, pedir um time por texto não funcionava, e o modelo
  escolhido na conversa ia para o provider errado.
- Correção: no `/v1` pelo Agno, o histórico enviado pelo cliente era descartado.
- Correção: provider principal inalcançável (conexão recusada ou sem resposta) agora aciona o
  reserva depois das novas tentativas; antes o turno falhava.
- Correção: parar por orçamento perdia o custo da chamada que tinha acabado de terminar.

### Sprint 95 — times do Agno: repetição, custo e motivo da parada

- Líder de time que delega a mesma tarefa em ciclo é avisado na terceira vez e parado
  na quinta, antes de o membro trabalhar de novo.
- O custo de um time é informado por chamada, com o modelo de cada membro. Time que
  falha ou é cancelado conta tudo o que já foi concluído.
- Correção: erro em uma ferramenta do líder encerrava o time inteiro como falha.
- O AgentOS mostra por que o turno parou, em vez de uma resposta vazia.

### Sprint 94 — espera por provider em todo o Agno e pendências da fase 2

- A espera por provider sobrecarregado passou para a chamada ao modelo: vale também no
  chat do painel, nos canais, na CLI, em times e no AgentOS, e repete só a chamada.
- Correção: o painel mostrava "ollama" para o login do ChatGPT e endpoints próprios. O
  provider do boot agora vem do `config.yaml`.
- Correção: trocar o modelo pela tela do AgentOS descartava as proteções do modelo.
- `bauer orchestrate run` ganhou `--yes`; sem terminal para confirmar, sai com erro.

### Sprint 93 — `/loop` da web e do Telegram pelo Agno

- O `/loop` do painel e o do Telegram executam pelo Agno. Limites, cancelamento e
  kill-switch param também no meio de uma rodada.
- Correção: no Agno, um provider sobrecarregado encerrava ou trocava o modelo na hora.
  Agora espera e repete até duas vezes, sem refazer ações, e a espera pode ser cancelada.
- Correção: no Agno, uma chamada ao modelo que falhava não entrava na contagem do run.
- Com o teto de custo atingido, a ferramenta que o modelo acabou de pedir não executa.
- `/loop` com `serve --local` recusa um provider do `config.yaml` que não seja local.

### Sprint 92 — orquestrador pelo Agno

- Os passos com ferramentas de `bauer orchestrate` executam pelo Agno.
- No Agno, uma chamada de ferramenta que o modelo escreve como texto é executada, e não
  mais entregue como resposta. Vale para todos os caminhos.
- Correção: um passo parado pelo kill-switch ou pelo orçamento era repetido.

### Sprint 91 — proteção contra repetição no Agno

- No motor Agno, uma leitura idêntica devolve o resultado anterior sem executar,
  falhas repetidas são avisadas e depois bloqueadas, e cinco repetições seguidas
  encerram o turno com o motivo. Vale para comandos, painel e canais.
- Correção: laços autônomos podiam terminar como "Resposta vazia" com a tarefa já
  feita, porque o modelo era chamado de novo sem uma mensagem.
- No Agno, a resposta de `agent run-one` e `bauer run` não traz mais a narração entre
  ferramentas, e recusas comuns de ferramenta não imprimem mais rastros de erro.

### Sprint 90 — `bauer run` pelo Agno

- `bauer run` executa pelo Agno, com o mesmo histórico, fallback de provider,
  veredito e códigos de saída.
- Os limites de tempo, custo e ferramentas e o kill-switch agora param também no meio
  de uma rodada, não só entre rodadas.
- Correção: no motor Agno, o custo de uma execução que falhava não era contado, e
  várias chamadas ao modelo contavam como uma.

### Sprint 89 — `agent run-one` pelo Agno

- `bauer agent run-one`, `voice ask` e as delegações por subprocesso executam pelo
  Agno. Modelos sem function calling nativo falham com o motivo em vez de usar tools.
- Correção: no motor Agno, uma chave de API da OpenAI era tratada como login do
  ChatGPT e o agente perdia as ferramentas.

### Sprint 88 — benchmark pelo Agno

- `bauer benchmark run` executa pelo Agno. Os scores não são comparáveis com os
  anteriores, medidos no motor nativo.

### Sprint 87 — paridade de providers no Agno

- **Segurança:** no motor Agno, providers sem `host` na config (Groq, Mistral,
  Anthropic, Azure e outros) enviavam a própria chave para `api.openai.com`.
  Agora a conexão é a mesma do motor nativo; sem endereço, o run falha.
- Ollama no Agno passa a receber `num_ctx` e `think`; `anthropic` usa a API própria.
- Modelo não configurado é erro, e não mais uma resposta de eco.
- Modelo que escreve a chamada de ferramenta como texto termina em falha, com o
  motivo, em vez de concluir sem executar nada.
- Login do ChatGPT no Agno informa os tokens gastos e transmite o texto aos poucos.

### Sprint 86 — provas do Agno como runtime único

- Agno fixado em `>=3.3.6,<3.4` nos testes e na imagem; antes a suíte validava
  a 3.0.10 e a imagem instalava a 3.3.6.
- O catálogo volta a reconhecer as ações do `agno.github` no Agno 3.3. Seis
  toolkits novos do SDK entram bloqueados.
- Testes de contrato fixam o comportamento do Agno em hooks, aprovação e
  cancelamento. Decisão e condições em
  [ADR 002](plans/adr/002-agno-runtime-unico.md).

### Sprint 85 — críticos da auditoria

- **Segurança:** `.env` fora do `BAUER_HOME` não define mais variáveis que
  executam código (`MCP_SERVER_*`, `LD_PRELOAD`…). `bauer doctor` numa pasta de
  terceiros executava o comando declarado ali. Opt-in:
  `BAUER_TRUST_PROJECT_ENV=1`.
- **Segurança:** o filtro de SSRF resolve IPv4 embutido em IPv6
  (`::ffff:127.0.0.1`, 6to4, NAT64, Teredo) e bloqueia multicast e reservados.
- **Segurança:** `bauer config set` grava segredos no `.env` ao lado do config
  em uso, com permissão 0600, e não mais no `.env` da pasta atual.
- `regex_search` roda em processo separado, com prazo de 10 s: um padrão ruim
  congelava o Bauer inteiro.
- O padrão do `/loop` continua sem limite, agora como `0`; README e banner
  dizem isso. `loop.*: 0` não zera mais o orçamento do autopilot. Ver
  [specs/sprint-85-audit-criticals](specs/sprint-85-audit-criticals/SPEC.md).

### Sprint 83 — rebuild Docker pelo agente

- A imagem traz o plugin `docker compose` (e `buildx`); `tools.timeout_seconds`
  aceita até 3600 s. Liberar `docker` segue opt-in em
  `tools.extra_allowed_commands`. Ver
  [specs/sprint-83-docker-compose-in-image](specs/sprint-83-docker-compose-in-image/SPEC.md).

### Sprint 82 — "parou" não é "cumpriu", gates fora de git, pytest na imagem

- O /loop pede um veredito (`RESULTADO: CONCLUIDO|PENDENTE`). Loop que
  encerra sem cumprir o objetivo vira `objetivo_pendente` (run `failed`), não
  mais `completed` com ✅.
- O gate `tests` passa a funcionar em workspace sem git (loops informam
  `tools_usadas`) e com o projeto numa subpasta; o pytest não herda mais a
  config de um diretório pai.
- A imagem Docker traz `pytest`. Ver
  [specs/sprint-82-loop-verdict-and-gates](specs/sprint-82-loop-verdict-and-gates/SPEC.md).

### Sprint 81 — custo real e sem "ponto de reflexão" no /loop do Telegram

- O /loop do Telegram passou a medir custo e chamadas ao modelo: os runs
  saíam com custo `null` e `llm_calls_count: 0`, e `loop.max_cost_usd` nunca
  era aplicado. O relatório final mostra o custo.
- O "ponto de reflexão" a cada 6 tools não é mais injetado em turno
  autônomo (/loop); ele fazia o loop desistir no meio da tarefa. Ver
  [specs/sprint-81-telegram-loop-accounting](specs/sprint-81-telegram-loop-accounting/SPEC.md).

### Sprint 80 — sem teto de tool calls por sessão

- `tools.max_tool_calls` agora tem padrão `0` = sem limite. O contador do
  `ToolRouter` nunca zerava entre turnos, e sessões longas de canal/serve
  paravam após 500 chamadas somadas ("limite de chamadas de ferramentas").
  O `AgnoAdapter` deixou de fixar 500. Ver
  [specs/sprint-80-tool-router-unlimited](specs/sprint-80-tool-router-unlimited/SPEC.md).

### Harness — execução autônoma governada (S7–S14)

Campanha de 2026-07-29 a 07-31. Objetivo: o agente não pode declarar sucesso sem
validação. Scorecard medido (`python -m evals.harness.medir`): **98%**, 21 dos 22
indicadores. Detalhes em [docs/harness/](docs/harness/README.md).

#### Mudança de comportamento
- **`kernel.enabled` agora é `true` por default.** Toda execução passa pelo
  `BauerKernel`. Motivo: `load_config` não mescla o config do diretório com o de
  `$BAUER_HOME` — com default `false`, qualquer projeto com `config.yaml` próprio
  e sem seção `kernel:` desligava a governança sem ninguém notar. Desligar agora
  exige escrever `enabled: false`.
- **Provider local (Ollama, LM Studio) custa US$ 0.** Antes caía no preço genérico
  de nuvem ($1/$4 por 1M) e um laço 100% local abortava no `--max-cost` em ~94
  rodadas sem ter gastado nada.

#### Adicionado
- **Gates de validação**: `Tests`, `Baseline` (ratchet — só falha nova reprova),
  `Scope`, `Secrets` (só linhas adicionadas do diff), `Diff` (contrato sem
  mudança = falso sucesso), `Acceptance` (roda `validation.commands` de verdade).
  Reprovação vira `replan_feedback` e o laço tenta corrigir.
- **`.bauer/task.yaml`** (`core/task/contract.py`): escopo, critérios de aceite,
  comandos de validação, nível de isolamento, `risk_level` e `requires_approval`.
  O `AcceptanceGate` usa o snapshot lido antes do run — agente que edita o próprio
  contrato não escreve o critério que vai julgá-lo.
- **Aprovação humana por contrato**: `risk_level` `high`/`critical` põe o run em
  `waiting_approval` e o Kernel para.
- **Isolamento por worktree** (`core/workspace/isolation.py`) — git worktree por
  run, publicado no fim ou preservado em falha.
- **`--local`** em `bauer agent` e `bauer serve`: rotea por `model.profiles_local`
  / `model.fallback_models_local` e **recusa subir** se algo apontar para a nuvem,
  nomeando o campo errado.
- **Invariante de capacidade do runtime** (`runtime_capability.py`): modo de tool
  calling (nativo × bridge) por provider, executado como invariante testada em vez
  de inferido em vários pontos.
- **Sinais de progresso** (`progress_signals.py`): estagnação detectada pelo hash
  do patch, não pela lista de arquivos.
- **Observabilidade**: 9 tipos de evento novos, `EVENT_TYPES` derivado do
  `EventType` (acabou a lista duplicada escrita à mão) e `emitir()` tolerante a
  bus ausente.
- **Suíte de avaliações** (`evals/harness/`): `medir.py` (scorecard) + runner com
  cenários de governança e resiliência.
- **Catraca de custódia** (`tests/test_arquitetura_custodia_kernel.py`): mapa de
  quem pode fechar run fora do Kernel, com contagem e motivo. Caminho novo falha;
  quando a contagem cai, o teste também falha pedindo para travar o ganho.

#### Corrigido
- **Perda de trabalho no worktree**: `not commit.committed` confundia "nada em
  stage" com "commit falhou", e o segundo caso APAGAVA o worktree com trabalho
  dentro. Agora considera `changed_files`.
- **Corrida no `/stream`**: o `fail_run` de timeout sobrescrevia um run que a
  thread órfã já tinha concluído — o desfecho dependia de quem ganhasse a corrida.
  `fail_run_se_nao_terminal()` respeita estado terminal.
- **`bauer agent run-one`**: o tratador de erro quebrava ao reportar o erro
  (`console.print(err=True)`); passou a usar um `Console` de stderr.
- Barra de status e banner passaram a mostrar o modelo que de fato respondeu.

### Bauer OS (Sprint 24 — alpha)
- Home unificada: rota `/` do desktop agrega agentes ativos, aprovações pendentes, tarefas agendadas com falha, budget do dia e últimas execuções (`GET /api/os/home`).
- Command Palette com roteador de intenções por LLM: comandos livres ("abre o navegador e pesquisa docs do Agno") viram skill + inputs via slot `auxiliary.intent_router`, executados pelo SkillExecutor (policy → approval → eventos). Fallback determinístico preservado quando o LLM está indisponível.
- Atalhos de navegação do palette só disparam em comandos curtos; frases compostas vão pro roteador.
- `windows.browser`: aliases de navegador padrão ("default", "padrão", "system") não são mais tratados como executável.
- "Agno" removido das sugestões do palette ("status agno" → "status do runtime"); segue visível apenas em telas técnicas (RFC-005).

## [0.9.0b1] - 2026-07-08

### Adicionado
- Closed beta do Bauer Agent Runtime documentado em `docs/BETA_CLOSED.md`.
- Roadmap oficial do runtime em `docs/ROADMAP.md`.
- README atualizado com comandos principais do Runtime beta.
- Exemplo de `config.yaml` documenta `runtime.default_adapter` e `runtime.adapters`.
- RFC-005 Bauer OS aceito como shell/experience do closed beta.

### Runtime
- Adapter nativo, adapter Agno, runs, sessions, Event Bus, scheduler, dashboard, Windows Skill Pack e observability consolidados como escopo do beta.
- Demo de 5 minutos documentada para validar Agno, policy, approvals, eventos, audit log, scheduler, worker e kill switch.

### Compatibilidade
- Configs antigas sem `runtime.adapters` continuam validas porque o loader aplica defaults.

---

## [0.2.0] — 2026-06-25

### Segurança
- `serve.host` default alterado de `0.0.0.0` para `127.0.0.1` — bind local por padrão
- `bauer doctor` emite `[AVISO DE SEGURANÇA]` quando host externo + `api_key` vazio
- vite atualizado `5.4.11 → 6.4.3` — fecha 4 CVEs (GHSA-67mh-4wv8-2f99, GHSA-4w7w-66w2-5vf9, GHSA-v6wh-96g9-6wx3, GHSA-fx2h-pf6j-xcff), 2 deles Windows-specific

### Adicionado
- CI: job `lint-critical` bloqueia merge em erros E9/F63/F7/F82 (sintaxe + imports indefinidos)
- CI: job `install-check` valida `uv sync --all-extras` + imports críticos + coleta de testes
- CI: `npm audit --audit-level=high` bloqueante no job `desktop-build`
- `verify_app` é agora **gate obrigatório** para `Gate.DELIVERY` — entrega sem smoke run verde não avança
- `verify_log.jsonl` — trilha de auditoria de todas as tentativas de verificação (máx 3 por sessão)
- `verify_result.json` ganhou campos `smoke_passed: bool` e `attempts: int`
- `log_suppressed(context, exc)` em `bauer/logging_config.py` — supressões intencionais com rastro em DEBUG
- `.editorconfig` — UTF-8, LF, indent por tipo de arquivo (4 py / 2 yaml/toml/json)
- `[tool.ruff.lint]` versionado em `pyproject.toml` — `select`/`ignore` saem do CI YAML e entram no repo

### Corrigido
- `cli.py:_start_embedded_server` usava `config` (variável do escopo externo) — renomeado para `config_path`
- 13 erros F821 em `agent.py`, `cli.py`, `tool_router.py`, `dag_renderer.py`
- `tool_router.py:2649` — `raw: Any = None` com `Any` não importado
- `agent.py:2641` — `Path` não importado no escopo local da função

### Documentação
- README: seção "Setup em 3 comandos" com `uv` + aviso de conflito `bauer.exe` no Windows

---

## [0.1.0] — 2026-04-15

Lançamento inicial. Principais capacidades:

### Adicionado
- CLI completa (`bauer chat`, `bauer agent`, `bauer serve`, `bauer gateway`, `bauer doctor`)
- Multi-provider: Anthropic, OpenAI, Google, Groq, OpenRouter e 10+ providers
- Fallback automático em 3 camadas (retry backoff → 429 fallback → provider index)
- App Factory com gate pipeline: DISCOVERY → PLANNING → IMPLEMENTATION → DELIVERY
- `verify_app` (stack detection + smoke run + 14 regras de diagnóstico + Delivery Score 11 checks)
- Loop fingerprint (args_sig MD5[:8]) + task ledger (TASKS.md no system prompt)
- Gateway Telegram/Discord com suporte a mídia, streaming e botões
- Desktop Tauri v2: SPA 8 telas + auto-update via GitHub Releases
- Autonomia: IterationBudget
- Kanban SQLite com DAG, swarm e decomposição por LLM
- Memory providers: vetorial com isolamento por workspace
- 5110+ testes

---

*Para a política de versionamento e checklist de release, ver [docs/release.md](docs/release.md).*
