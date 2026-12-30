# Sprint 106 — respostas longas faladas com a voz configurada

**Defeito:** resposta acima de 4.096 caracteres dava 503 no `/speak`, e o painel a lia com a
voz do navegador.

## Contrato

1. O painel divide a resposta em partes (300 caracteres a primeira, até 900 as demais) e as
   toca em ordem, com no máximo uma pedida adiante.
2. Falha depois de começar: uma nova tentativa e, se persistir, aviso; nunca outra voz.
3. Falha antes de começar: voz do navegador, como antes.
4. Clicar no microfone, pausar a escuta, nova resposta ou sair da tela interrompem a fala.
5. No servidor, a Inworld aceita até 20.000 caracteres; os demais provedores, 4.096.
