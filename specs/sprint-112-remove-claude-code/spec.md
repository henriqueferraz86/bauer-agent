# Sprint 112: remover o Claude Code

O dono queria os modelos Claude no chat com todas as ferramentas. O login da assinatura só vale dentro do
programa oficial, então a integração da sprint 107 ficou restrita a leitura e confundia mais do que ajudava.

- Remove a tela de login, as rotas `/api/auth/claude-code/*`, a ferramenta `claude_code` e a instalação na imagem.
- Claude no chat: OpenRouter ou chave da API da Anthropic.
- A pasta `BAUER_HOME/claude-code` de instalações existentes não é apagada pelo código: sair da conta com o
  programa oficial antes de atualizar.

Aceite: nenhuma rota, ferramenta ou tela com o nome; suíte, tipos e painel verdes.
