# Arquitetura — Sprint 87

`bauer/core/runtime/agno_models.py` traduz o cliente devolvido por
`commands._runtime._build_client` para a classe de modelo do Agno. Não há segunda
tabela de endereços. Sem endereço, credencial recusada ou provider desconhecido,
o run termina com `RuntimeAdapterError`.

| Cliente do Bauer | Modelo Agno | Observação |
|---|---|---|
| `OpenAIClient` em api.openai.com | `OpenAIChat` | |
| `OpenAIClient` nos demais | `OpenAILike` | mantém o papel `system`; `OpenAIChat` o troca por `developer` |
| `AnthropicClient` | `Claude` | endereço fixo |
| `OllamaClient` | `Ollama` | envia `num_ctx` e `think`; o caminho `/v1` anterior não enviava |
| ChatGPT OAuth | `ChatGPTOAuthModel` | stream síncrono agora é incremental |

## Provider × recurso

Conexão = endereço e chave corretos, verificados sem rede em
`tests/test_agno_provider_parity.py`. Os demais usam modelo real, com
`experiments/agno_fase1/provider_matrix.py`.

| Provider / modelo | Conexão | Chat | Tool call | Stream |
|---|---|---|---|---|
| ollama / qwen3:0.6b | ok | responde, com conteúdo errado (modelo de 0,6B) | ok | ok |
| ollama / phi4-mini | ok | ok | **recusado**: escreve a chamada como texto | **recusado** |
| ollama / qwen2.5-coder:3b | ok | ok | **recusado**: escreve a chamada como texto | **recusado** |
| openrouter | ok | não testado | não testado | não testado |
| openai (login ChatGPT) | testes com cliente falso | não testado | não testado | não testado |
| demais 22 da suíte | ok | sem credencial | sem credencial | sem credencial |

## Lacunas conhecidas

- O login do ChatGPT não informa uso de tokens ao Agno.
- O stream assíncrono do login do ChatGPT ainda é entregue de uma vez.
- Modelos sem tool calling nativo, que o motor nativo atendia lendo JSON do
  texto, deixam de poder usar tools.
