# Arquitetura — Sprint 94

`observe_model` envolve os quatro pontos em que o Agno chama o provider (com e sem
stream, síncrono e assíncrono). A repetição do turno que a sprint 93 pôs em `agno_turn`
saiu: repetir a chamada é mais simples e não depende do histórico.

No caminho assíncrono a espera roda em thread, para não parar o servidor.
