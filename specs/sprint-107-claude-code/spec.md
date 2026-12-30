# Sprint 107 — Claude Code oficial no Bauer

## Pedido
Conectar o Bauer ao Claude Code pelo painel, com login no navegador e sem terminal.

## Regra da Anthropic (lida em 2026-12-30)
<https://code.claude.com/docs/en/legal-and-compliance>: outro aplicativo não pode oferecer
o login do Claude nem coletar, guardar ou intermediar credenciais. O usuário pode entrar
com a própria assinatura no binário oficial sem modificação.

## Decisões
- O painel inicia `claude auth login`, mostra o link e repassa o código à entrada do mesmo
  processo. O código não vai para log nem disco; o Bauer nunca abre `.credentials.json`.
- Configuração própria em `BAUER_HOME/claude-code` (0700).
- A ferramenta `claude_code` só existe com login feito, pede aprovação (`tool.approval`) e
  roda `claude -p --restricted` com Read, Glob e Grep, sem `.env`, sem MCP e sem extensões.
- O processo recebe um ambiente mínimo, sem as chaves do Bauer.
- O botão de parar do chat encerra o processo.
- A imagem só traz o binário com `CLAUDE_CODE_VERSION`; o repositório não o distribui.

## Verificado com o binário oficial 2.1.353 e um servidor de modelo falso
Recusados: arquivo fora da pasta, atalho para fora, `/etc/passwd`, `.env` (leitura e busca),
`Bash` e `Write`. Permitido: arquivo comum da pasta.

## Limites
- Uso pessoal do dono; a página da Anthropic não trata exatamente deste caso.
- Segredos fora de arquivos `.env` dentro da pasta podem ser lidos e enviados.
- Conversa aberta antes da conexão pode precisar ser reaberta para ver a ferramenta.
- Tarefa com modelo real só pode ser testada depois do login do dono.
