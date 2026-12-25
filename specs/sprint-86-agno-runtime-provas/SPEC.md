# Sprint 86 — Provas do Agno como runtime único

Plano 069, fase 0.

## Objetivo

Medir se o Agno sustenta as garantias do Bauer Kernel e decidir se a migração segue.

## Escopo

- Alinhar a versão do Agno entre `uv.lock` e Dockerfile (era 3.0.10 nos testes e 3.3.6 na imagem).
- Provas executáveis sem rede e testes de contrato.
- ADR 002.

## Fora de escopo

- Alterar caminhos de execução, Kernel ou `bauer_native`.
- Liberar toolkits novos do Agno.
- Reconstruir a imagem ou publicar na Beelink.

## Critérios de aceite

- As seis perguntas do plano têm resposta medida.
- Nenhum toolkit do Agno fica `unreviewed`, e nenhum novo fica habilitado.
- Suíte completa, Ruff bloqueante e `uv lock --check` verdes.
