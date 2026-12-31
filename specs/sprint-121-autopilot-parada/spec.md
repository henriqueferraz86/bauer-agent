# Sprint 121: autopilot, parada e recuperação (plano 070 fase 2, plano 071 etapa 5)

## O que muda

- **Parar** (`bauer autopilot stop`) e o bloqueio geral encerram o container e guardam o trabalho parcial para revisão.
- **Queda:** quem comanda segura a entrada padrão dos containers e uma trava na pasta da execução. Se ele cair, os containers se encerram sozinhos. Quando o painel sobe, ou antes da próxima execução, o trabalho parcial é guardado e o resto é limpo. A execução fica como `interrupted`.
- **Disco:** 5 GB por execução (`--disk`), medidos de fora do container a cada 5 segundos. Um arquivo não passa de 2 GB. Não começa se a máquina não tiver esse espaço e mais 2 GB. A saída dos containers não é mais guardada também pelo Docker.
- **Reserva:** depois de uma falha do principal, a reserva responde direto por 1 minuto, e a espera dobra a cada nova falha, até 15. Recusa do OpenRouter ou falha ao conectar não conta mais como gasto desconhecido, então a reserva também serve a um principal pago.
- **Repetição:** 16 ações seguidas que só repetem outras do mesmo turno, com o mesmo resultado, encerram o turno; na oitava o modelo é avisado. Edição ou resultado diferente zera a conta. Vale para todos os agentes, não só para o autopilot.

## Verificado com Docker e modelo real

- Parar e bloqueio geral: menos de 2 segundos, com o trabalho parcial guardado.
- Dono morto à força: containers encerrados em menos de 1 segundo; o painel recolheu a execução ao subir, com o gasto preservado.
- Limite de disco de 0,3 GB cortou uma gravação de 0,9 GB.
- Principal inexistente: a reserva fez o trabalho, com um pedido só ao principal.
- Repetição sem fim, com modelo roteirizado: 38 ações em vez de 100, sem contar como sucesso.

## Erros achados no caminho e corrigidos

- Parada pedida enquanto o container ainda nascia se perdia.
- O gasto só era salvo no fim; numa queda aparecia zerado.
- Parado no meio, o quadro interno apareceria como mudança no `TASKS.md` do projeto.

## Lacunas para as próximas etapas

- Entre duas medições, o disco pode passar do limite por alguns segundos.
- Reinício da máquina foi simulado com a morte do processo e dos containers, não com a máquina desligada.
- Sem reserva, a falha do principal ainda gasta um pedido por tentativa.
- O motivo mostrado quando a repetição corta é genérico ("a tarefa ficou travada"); a tela da etapa 6 deve dizer qual foi.
- Execuções guardadas não são apagadas sozinhas.
- O roteiro de publicação ainda não espera um autopilot em andamento.
- No Windows não há como saber se o dono morreu; a execução nunca é tomada.
- Continuam da fase 1: login do ChatGPT sem renovação, `dist`/`build`/`target` fora da cópia e plano de um passo só.
