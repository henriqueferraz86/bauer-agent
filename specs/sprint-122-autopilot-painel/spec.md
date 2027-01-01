# Sprint 122: autopilot pelo painel (plano 071, etapa 6)

## O que muda

- **Cartão em Projetos:** meta, modelo principal e reserva, tempo, gasto, pedidos e comando de conferência. As escolhas da última vez voltam preenchidas. A assinatura do ChatGPT é sugerida como principal e a OpenRouter como reserva.
- **Acompanhar:** etapa, tempo, gasto, pedidos, última ação e tarefa atual, com botão Parar.
- **Revisar:** o que mudou, arquivo por arquivo, com a diferença. **Aplicar** leva só os arquivos escolhidos, todos ou nenhum; **Descartar** joga fora o resto.
- **Pasta que mudou:** se um arquivo do projeto mudou depois da cópia, ele fica de fora e o painel avisa. Nada é sobrescrito.
- **Proteções:** caminho fora do projeto ou que passe por um atalho é recusado; falha no meio da gravação desfaz tudo; o que havia antes fica guardado; texto vindo do container é mascarado.
- **`.env`:** o painel avisa que ele fica fora da cópia.
- **Motivo:** quando a repetição corta a tarefa, o painel diz isso.
- Execuções já revisadas: ficam as 20 mais novas por projeto. As que esperam revisão nunca são apagadas.
- Tudo chega desligado: o autopilot só começa quando a pessoa liga.

## Verificado pelo navegador, com Docker e modelo real

- Meta cumprida em 28 segundos: um arquivo corrigido, um criado e um apagado, com a conferência passando e a pasta do projeto intacta até Aplicar.
- Arquivo alterado por fora depois da cópia: avisado e preservado; os outros dois foram aplicados com o dono certo.
- Parar no meio: trabalho parcial oferecido para revisão e descartado.
- Nenhum container ou volume sobrou. Tela conferida em largura de celular.

## Erros achados no caminho e corrigidos

- Sem modelo principal, a reserva assumia o lugar dele sem avisar.
- Uma linha ilegível do container escondia o quadro válido anterior.
- Depois de descartar, a diferença mostraria o arquivo como apagado.
- Um teste antigo esperava o ano de 2026 e passou a falhar na virada do ano; agora usa o ano corrente.

## Lacunas para as próximas etapas

- Ainda só um autopilot por vez em todo o Bauer (etapa 7).
- Arquivo que mudou no projeto não pode ser juntado pelo painel: resta copiar à mão ou rodar de novo.
- Não há botão para desfazer o que foi aplicado; o conteúdo anterior fica na pasta da execução.
- O login do ChatGPT não foi usado neste teste; será na etapa 8.
- O bit de execução de um arquivo novo (`chmod +x`) não é preservado.
- Continuam: login do ChatGPT sem renovação, `dist`/`build`/`target` fora da cópia e plano de um passo só.
