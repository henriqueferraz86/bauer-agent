# Plano 070: autopilot por projeto, isolado e controlado pelo painel

**Situação:** aprovado em 30/12/2026. Fases 0 (sprint 110) e 1 (sprint 115) concluídas. O autopilot continua desligado.

## O que você vai ter

Em **Projetos**, cada projeto ganha um cartão "Autopilot". Você escreve a meta, define o limite de gasto e de tempo e liga. Ele trabalha só naquele projeto, você acompanha o andamento, pode parar a qualquer momento e revisa o resultado antes de ele entrar na pasta de verdade.

## Como está hoje (conferido em 30/12/2026)

- O autopilot já trabalha em uma pasta por vez, com metas e quadro de tarefas próprios. Só dá para ligar por comando.
- A meta e os limites (US$ 2 e 30 minutos) ficam em uma configuração única, igual para todos os projetos.
- O container do Bauer roda como administrador e enxerga todos os projetos registrados, as chaves de acesso e o controle do Docker da máquina. Um comando errado do autopilot teria esse mesmo alcance.
- O isolamento leve do Linux está bloqueado dentro desse container. O caminho viável é um container separado.
- Já existe no código uma peça que cria containers restritos por tarefa, mas só os testes a usam hoje.
- Projetos sem histórico Git não teriam como desfazer uma alteração ruim.

## Como vai funcionar

1. Você liga o autopilot em um projeto.
2. O painel faz uma **cópia de trabalho** do projeto e cria um container só para ele.
3. O autopilot planeja e executa a meta dentro desse container.
4. Ao terminar, atingir um limite ou ser parado, o container é encerrado.
5. O painel mostra o que mudou. Você escolhe **Aplicar** ou **Descartar**.

### O que o container do autopilot não recebe

- Os outros projetos.
- O controle do Docker.
- O login do ChatGPT, o do Claude Code e as chaves do OpenRouter, da Inworld e do painel.
- Acesso à rede da casa e aos outros containers.
- Permissão de administrador da máquina.

Ele também terá limite de processador, memória e número de processos, e não voltará sozinho depois de um reinício da máquina.

### Como ele usa suas assinaturas e o OpenRouter

O container não recebe login nem chave. Ele pede cada resposta a um **porteiro de modelos**, que roda no Bauer principal. O porteiro confere o pedido, usa a sua conta e devolve só a resposta.

- No cartão do projeto, você escolhe o modelo principal e, se quiser, um reserva. Exemplo: ChatGPT como principal e OpenRouter como reserva.
- O reserva só entra se você marcar, porque o OpenRouter cobra por uso.
- Cada execução recebe uma senha temporária, que só vale para aquele modelo, aquele limite e enquanto o container existir.
- O porteiro só atende pedidos de modelo. Ele não dá acesso ao painel nem às ferramentas do Bauer.

| Conta | Entra na primeira versão? | Como o gasto é limitado |
|---|---|---|
| ChatGPT (assinatura) | Sim | Número de pedidos, tokens e tempo. Não há cobrança por uso em dólar, mas consome a cota do seu plano |
| OpenRouter | Sim, com a chave que você já tem | Valor em dólar, tempo e número de ações |
| Claude Code (assinatura) | Não, fica para uma etapa seguinte | A definir |

**Por que o Claude Code fica para depois:** a Anthropic só permite usar essa assinatura pelo programa oficial, então ela não pode passar pelo porteiro. Seria preciso rodar o programa dentro do container com um login próprio, que ficaria ao alcance do autopilot. Além disso, o login no seu painel ainda não foi feito nem testado.

## Decisões que preciso de você

| Decisão | Minha recomendação | Alternativa |
|---|---|---|
| Onde ele escreve | Em uma cópia, e você aplica depois de revisar | Direto na pasta: mais simples, mas sem volta nos projetos sem Git |
| Modelos | **Decidido por você:** assinaturas e OpenRouter, pelo porteiro de modelos | |
| Internet | Liberada, com a rede da casa bloqueada | Só o endereço do modelo: mais seguro, mas ele não pesquisa nem baixa pacotes |
| Quantos ao mesmo tempo | Um projeto por vez no começo | Vários: fica para depois do teste real |

Você não precisa criar chave nova. Se quiser uma segunda barreira de gasto, pode definir um limite de crédito na chave atual, direto no OpenRouter.

## Fases

Cada fase é uma PR própria, com testes. O que der errado ou faltar em uma fase entra na seguinte.

### Fase 0: provar o isolamento

- Criar o container restrito de um projeto de teste e tentar sair dele: ler outro projeto, usar o Docker, ler chaves, abrir o painel do Bauer e acessar a rede da casa.
- Provar o porteiro com uma chamada pelo ChatGPT e outra pelo OpenRouter, sem login nem chave dentro do container.
- Conferir como o Bauer registra o gasto da assinatura. Hoje o autopilot bloqueia uma tarefa quando o custo é desconhecido.
- Escolher como bloquear a rede da casa sem afetar os outros containers da máquina. Se exigir mudar regra de rede da máquina, paro e pergunto antes.
- **Pronto quando:** todas as tentativas falham e as duas chamadas ao modelo funcionam.

### Fase 1: autopilot dentro do container

- Meta, limites e estado separados por projeto.
- Porteiro de modelos com senha temporária, limites por conta e reserva opcional.
- Cópia de trabalho, execução, encerramento e limpeza.
- Sem isolamento disponível, o autopilot não liga. Ele nunca volta a rodar no container principal por conta própria.
- **Pronto quando:** uma meta real e barata termina, respeita o limite e não altera a pasta original.

### Fase 2: parada e recuperação

- Parar encerra o container, e não apenas avisa o autopilot.
- A parada geral do Bauer para todos.
- Queda do painel ou reinício da máquina não deixa container trabalhando sem controle.
- **Pronto quando:** cada um desses casos foi provocado e passou.

### Fase 3: painel

- Cartão em Projetos: meta, modelo principal e reserva, limites, ligar, parar, gasto, tempo e tarefa atual.
- Tela de revisão das mudanças, com Aplicar e Descartar.
- Aplicar confere se a pasta original mudou nesse meio-tempo. Se mudou, avisa em vez de sobrescrever.
- **Pronto quando:** o ciclo completo funciona só pelo painel.

### Fase 4: teste real e produção

- Primeiro em um projeto pequeno, com limite de 15 minutos: uma vez pelo ChatGPT e outra pelo OpenRouter, esta com teto de US$ 0,50.
- Atualização da produção com backup, só com seu ok. O autopilot entra desligado.
- **Pronto quando:** você ligou, acompanhou, revisou e aplicou um resultado.

## Riscos que continuam

- O autopilot ainda pode enviar para a internet o conteúdo do projeto em que trabalha. Não ligue em um projeto com senhas ou dados sensíveis na pasta. O plano inclui um aviso quando houver arquivo de senhas (`.env`), que fica fora da cópia.
- O valor gasto é estimado pelo Bauer. O porteiro corta os pedidos ao atingir o limite, mas uma resposta em andamento pode passar um pouco dele.
- O autopilot disputa a cota da assinatura do ChatGPT com o seu uso normal. Por isso há limite de pedidos e tokens.
- O acesso à assinatura do ChatGPT é experimental no Bauer e pode parar se a OpenAI mudar o serviço.
- Projetos grandes demoram mais para copiar. Pastas que podem ser recriadas, como as de dependências, ficam fora da cópia.
- Container isola bem, mas não é uma máquina separada. Uma falha grave do próprio Linux poderia ser explorada.

## Fora deste plano

- Claude Code como motor do autopilot (etapa seguinte).
- Vários projetos ao mesmo tempo (fleet).
- Isolar também o chat e o daemon, que continuam no container principal.
- Publicar, fazer push ou deploy automaticamente.
