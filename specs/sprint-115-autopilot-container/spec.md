# Sprint 115: autopilot dentro do container (plano 070, fase 1)

## Regras
1. O projeto é copiado para um volume próprio. A pasta original só é lida.
2. `.env`, chaves, `.git`, estado do Bauer e pastas recriáveis ficam fora da cópia e do resultado.
3. O container recebe só uma senha temporária. Os logins vão ao porteiro pela entrada padrão.
4. O gasto que vale é o do porteiro. O container não sabe o preço e não decide o saldo.
5. A reserva só existe se o operador escolher. Ela entra quando a assinatura falha; falha em conta paga
   encerra a execução, porque o valor cobrado fica desconhecido.
6. Sem Docker 28 ou mais novo, não roda. Um autopilot por vez.
7. O resultado é conferido fora do container e guardado para revisão, com a saída do comando de
   conferência (`--check`). Aplicar fica para a fase 3.

## Achados desta fase
- O porteiro recusava resposta em partes, e o Agno só pede assim. Agora a resposta é entregue nesse formato.
- Teto de custo 0 é "esgotado" para o controlador e "sem teto" para o despachante.
- O quadro interno reescrevia o `TASKS.md` do projeto na cópia.

## Lacunas para a próxima fase
- Se o processo que comanda morrer, o container continua até alguém limpar (fase 2).
- O volume não tem limite de disco.
- O login do ChatGPT não é renovado durante a execução; por isso ela é recusada se ele vencer antes do fim.
- Mudança legítima do autopilot no `TASKS.md` do projeto é descartada.
- `dist`, `build` e `target` ficam de fora mesmo quando são código do projeto.
- O plano da meta tem um passo só; o planejador padrão não divide o trabalho.
- `bauer runtime autopilot`, o antigo, ainda existe fora do container, desligado.
- Parar no meio descarta o trabalho parcial; guardar para revisão fica para a fase 2.
- Com o principal fora do ar, cada passo ainda tenta ele antes da reserva e conta dois pedidos.
- Modelo fraco pode repetir ações até o teto de 100; o teto segura, mas a execução se perde.
