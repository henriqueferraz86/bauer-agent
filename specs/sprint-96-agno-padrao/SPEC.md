# Sprint 96 — painel, /v1 e canais no turno comum, com Agno como padrão

Plano 069, fase 3, terceira parte.

## Critérios de aceite

- Conversa iniciada no motor nativo continua no Agno com o mesmo histórico.
- O transcript enviado ao `/v1` chega inteiro ao modelo, sem duplicar o salvo.
- Provider principal fora do ar: o reserva do config responde; sob `--local`, só locais.
- Telegram: time pedido por texto executa, e o modelo da conversa usa o provider dele.
- Orçamento ou cancelamento no meio do turno: nenhuma ferramenta a mais e custo contado.
- Sem `config.yaml`, o painel segue no nativo: não há provider para o Agno.

Fora: chat interativo da CLI (sprint 97).
