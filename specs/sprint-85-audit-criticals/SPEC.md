# SPEC — Sprint 85: críticos da auditoria

## Pedido

2026-12-25: corrigir os cinco críticos da auditoria, com testes; o resto fica
de fora.

## Causas e comportamento

| Problema | Causa | Agora |
|---|---|---|
| `bauer doctor` numa pasta de terceiros executa código | sem `~/.bauer/.env`, o `load_config` lê o `.env` da pasta atual, e `MCP_SERVER_*` vira comando | fora do `BAUER_HOME`, `load_dotenv` ignora (com aviso) variáveis que levam a execução; `BAUER_TRUST_PROJECT_ENV=1` no ambiente libera |
| SSRF por `http://[::ffff:127.0.0.1]/` | o IPv6 mapeado não pertence a nenhuma rede IPv4 da lista | `unwrap_ip` extrai o IPv4 embutido antes de toda checagem, inclusive em browser, GitLab e SearXNG |
| `config set GROQ_API_KEY` grava no `.env` da pasta atual, 0664 | `env_path=".env"` relativo ao cwd | grava ao lado do config em uso (o arquivo que o `load_config` lê), 0600 |
| Limites do `/loop` divergem do README | a sprint 79 pôs um padrão enorme e o README ficou com 30 min/120/US$ 2 | **decisão do operador: continua sem limite.** Padrão `0`, README e banner corrigidos |
| `(a+)+$` congela o processo | `re` segura o GIL; timeout por thread não age | `regex_search` roda em subprocesso morto após 10 s; `search_text` (literal) segue em processo |

Com o padrão `0` no loop, o autopilot faria `min(limite, 0)`, ou seja,
orçamento zero. Ele agora trata `0` como sem limite.

## Compatibilidade

- Quem define `MCP_SERVER_*` no `.env` de um projeto precisa movê-lo para
  `~/.bauer/.env` ou exportar `BAUER_TRUST_PROJECT_ENV=1`. O `env_file` do
  Docker Compose não muda: ele vira ambiente real.
- Chaves de API e demais variáveis no `.env` do projeto continuam valendo.

## Fora do escopo

- Um `config.yaml` de terceiros carregado como config ativo ainda pode declarar
  `mcp.servers`.
- O `.env` de uma pasta ainda pode trocar endpoints (`OLLAMA_HOST`).
- A validação de URL resolve o DNS antes do request; um DNS que muda entre as
  duas resoluções (rebinding) continua possível. Falha de DNS segue liberada.
