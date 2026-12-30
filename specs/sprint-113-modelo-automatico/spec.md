# Sprint 113: modelo automático e modelo por agente

## Pedido
Trocar de modelo conforme a dificuldade do pedido e escolher o modelo de cada agente, usando a
assinatura do ChatGPT como principal e a OpenRouter como reserva.

## Regras
1. Ordem: escolha do agente, automático por complexidade, modelo do chat, padrão do config.
2. Escolher um modelo à mão desliga o automático; "Automático" o religa.
3. Reserva só entra quando o principal falha, e a troca aparece no chat.
4. `--local` ignora qualquer escolha fora da máquina.

## Lacunas para a próxima fase
- Times (`bauer.*`) seguem o modelo do chat, sem classificar a dificuldade de cada etapa, e não têm reserva.
- O AgentOS lê a escolha por agente ao iniciar.
- A ferramenta `cronjob` grava agendamentos que nenhum processo executa na instalação em Docker, e
  o painel não os mostra. Precisa de um agendador ligado e de uma tela.
