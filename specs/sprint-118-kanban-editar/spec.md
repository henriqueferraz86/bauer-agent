# Sprint 118: criar, editar, excluir e detalhar cards (plano 071, etapa 2)

## Regras
1. Card criado no painel nasce em "A fazer". Criar não manda executar.
2. Editar e excluir exigem a versão que a pessoa viu. Se título, descrição, prioridade ou responsável mudaram,
   a resposta é 409 e nada é gravado. Comentário novo não conta como mudança.
3. Card em execução (com posse válida) não pode ser editado nem excluído. Card com dependentes não pode ser excluído.
4. Excluir guarda o card inteiro na lixeira antes de tirá-lo do quadro. O número nunca é reaproveitado.
5. Linha da descrição que o `TASKS.md` leria como campo, comentário, divisor ou card ganha uma barra no arquivo
   e volta igual na leitura.
6. Segredo mascarado no painel não substitui o original quando o campo não foi mudado.
7. "Detalhar" roda com cinco ferramentas de leitura, sem arquivo de senha, com segredos mascarados, até 5 minutos
   e 40 ações, um por card e dois ao mesmo tempo. O texto da pessoa fica; só o detalhamento anterior é trocado.
8. Se o card mudou enquanto o agente lia, nada é sobrescrito. Reinício no meio fecha a execução sem retomar.

## Lacunas para as próximas etapas
- Etapa 3: responder às dúvidas do detalhamento e continuar a partir da resposta.
- O texto anterior de cada edição fica no histórico, mas o painel ainda não tem botão para voltar a ele.
- `bauer kanban-migrate` transforma itens de lista da descrição em comentários. Corrigir antes de migrar o quadro.
- A lixeira não tem limpeza automática.
