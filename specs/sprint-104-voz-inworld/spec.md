# Sprint 104 — voz da Inworld no Bauer Agent

**Pedido:** usar no Bauer Agent as vozes da Inworld que o Bauer Voice já usa.

## Contrato

1. `BAUER_TTS_PROVIDER=inworld` fala e `STT_PROVIDER=inworld` transcreve; as duas opções
   são independentes e usam a mesma `INWORLD_API_KEY`.
2. Variáveis e padrões iguais aos do Bauer Voice (voz `Heitor`, `inworld-tts-2`,
   `inworld/inworld-stt-1`).
3. O texto e o áudio saem da máquina: `auto` nunca escolhe a Inworld e `--local` a recusa.
4. Falha não expõe a chave nem o texto enviado, e não troca de voz em silêncio.
5. Vale em `/speak` e `/transcribe` (painel), Telegram, CLI e conversa por voz.

## Fora do escopo

Conversa em tempo real (WebRTC), fala em streaming e escolha de voz pelo painel.
