# Sprint 109 — catálogo do Agno enxuto e Finanças

Conferência dos 69 itens incompatíveis (2026-12-30): 53 repetem o Bauer, são peças internas
ou não servem; 16 têm uso próprio, e `agno.finance` estava marcado como duplicado por engano.

- Os 53 saem da tela (API do painel), não do registro: a recusa continua.
- 15 viram `blocked`, com o adaptador que falta.
- `agno.finance`: 11 ações de leitura, fonte fixa no Yahoo, código da ação conferido antes da rede.
- Chat: 7 consultas, só com o pacote instalado e onde o turno já busca na web.

Fora: escolher outra fonte de dados, ordens de compra, recomendação de investimento.

Achados do teste real: `Ticker.news` do yfinance está fora do ar no Yahoo; as manchetes vêm da
busca do Yahoo, que não cobre códigos da B3 (o retorno manda usar `web_search`).
