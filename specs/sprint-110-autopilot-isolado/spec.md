# Sprint 110: prova do isolamento do autopilot (plano 070, fase 0)

## Desenho

- **Trabalho:** container sem privilégios, sistema só leitura, em uma rede Docker interna com
  `gateway_mode_ipv4=isolated`. Sem essa opção, o host ainda responde na rede interna.
- **Porteiro:** container separado, na rede interna e em uma de saída. Guarda os logins em memória.
  Não roda no container principal, porque isso colocaria o painel ao alcance do trabalho.
- O porteiro resolve o nome, recusa se houver qualquer endereço não público e conecta no IP conferido.

## Resultado (30/12/2026)

49 verificações, nenhuma fuga. Rede local, VPNs e host respondem a um container
comum e não respondem ao isolado, nem direto nem pelo porteiro. ChatGPT e OpenRouter responderam sem
login no container. O ChatGPT informa os tokens, então o gasto da assinatura não fica desconhecido.

## Defeitos achados no teste

- O volume vazio voltava a ser do root a cada container (`volume-nocopy`).
- `docker rm --force` deixava os volumes anônimos da imagem (`--volumes`).

## Para a fase 1

- Respostas em partes (stream): o porteiro ainda recusa.
- O preço estimado pelo Bauer dentro do container não vale para a assinatura; o saldo é o do porteiro.
- O login do ChatGPT vence; execuções longas precisam receber um novo.
- Copiar o projeto por `tar` na entrada padrão: não exige o caminho do host e deixa `.env` de fora.
- Se quem ligou o porteiro morrer, o container continua até alguém limpar: tratar na fase 2.
- Site no IP público da própria casa não é reconhecido como interno.
