# Sprint 117: quadro vivo e cards que abrem (plano 071, etapa 1)

## Problema
O quadro consultava a cada 8 s e escondia a falha. As consultas automáticas das telas dividiam a cota de
60 acessos por minuto com os pedidos do usuário, e parte era recusada.

## Regras
1. Leitura do painel com login válido tem cota própria, dez vezes a comum. Sem login, com cookie inválido,
   escrita e `/stream` continuam na cota comum.
2. Falha de leitura responde 503; o painel mantém o último quadro, diz de que hora ele é e tenta de novo.
3. Projeto pedido e não encontrado responde 404. Nunca mostra o quadro de outro.
4. O quadro atualiza a cada 3 s com a tela visível e na hora em que ela volta a ficar visível.
5. O card abre com descrição, comentários, histórico, execuções e último erro, com segredos mascarados.
6. Olhar um card não grava nada no projeto.
7. A descrição mantém as quebras de linha; em "Concluída", a mais recente fica em cima.

## Lacunas para as próximas etapas
- Mover, criar, editar e excluir ainda não existem no painel (etapas 2 e 3).
- Card criado pelo chat nasce em "Pronta" por padrão. O modo automático (etapa 4) não pode pegar esses
  cards sem o usuário saber.
- Sem login no painel, as consultas continuam na cota comum.
- A descrição é texto livre dentro do `TASKS.md`: linha como `status: x` ou `## [TODO] x` seria lida como
  campo ou como outro card. A etapa 2, que deixa escrever pelo painel, precisa tratar isso.
