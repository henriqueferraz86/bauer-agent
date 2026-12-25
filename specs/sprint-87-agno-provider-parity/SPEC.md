# Sprint 87 — Paridade de providers no Agno

Plano 069, fase 1.

## Problema

O adaptador Agno só conhecia o endereço de OpenRouter e Ollama. Para qualquer
outro provider sem `host` na config, o SDK usava `api.openai.com`, levando a
chave do outro fornecedor (reproduzido com chaves fictícias em Groq, Mistral,
Anthropic e Azure). Modelo não configurado virava eco com status de sucesso.

## Escopo

- Conexão derivada de `_build_client`, a mesma do motor nativo.
- `anthropic` e `ollama` pelas classes próprias do Agno.
- Eco só na suíte de testes.
- Recusa explícita de modelo que escreve a chamada de tool como texto.
- Motivo real da falha no evento `run.failed`.

## Fora de escopo

- Remover o motor nativo ou o Kernel.
- Publicar na Beelink.

## Critérios de aceite

- Cada provider usa o próprio endereço e a própria chave.
- Nenhum provider configurado cai em eco.
- Tabela provider × recurso publicada em [ARCHITECTURE.md](ARCHITECTURE.md).
