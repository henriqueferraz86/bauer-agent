# Estágio 1: pega o binário do Ollama da imagem oficial (evita download durante build)
FROM ollama/ollama:latest AS ollama-bin

# Estágio 2: imagem final leve com Python + binário Ollama copiado
FROM python:3.12-slim

WORKDIR /app

# gcc para compilar pacotes Python nativos. docker-compose/buildx: sem o
# plugin, `docker compose build` (rebuild de projeto registrado) não existe
# no container mesmo com `docker` liberado em tools.extra_allowed_commands.
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    docker.io \
    docker-cli \
    docker-compose \
    docker-buildx \
    && rm -rf /var/lib/apt/lists/*

# Copia o binário Ollama do estágio anterior
COPY --from=ollama-bin /usr/bin/ollama /usr/local/bin/ollama

# Dependências Python — instala deps primeiro (cache layer), depois copia código
COPY pyproject.toml .
COPY README.md .
# O metadata do pacote precisa existir aqui; sem isso o pip cai no fallback e
# os extras novos de `server` podem ficar fora da imagem silenciosamente.
RUN mkdir -p bauer
COPY bauer/__init__.py ./bauer/__init__.py
# Instala só as dependências (sem o pacote ainda) para aproveitar cache do Docker
RUN (pip install --no-cache-dir ".[server]" --no-build-isolation 2>/dev/null || \
    pip install --no-cache-dir \
      typer rich pydantic pyyaml httpx psutil prompt-toolkit cryptography \
      ddgs beautifulsoup4 sqlalchemy openai anthropic ollama playwright pillow keyring \
      websockets "agno[os]>=3.3.6,<3.4" "PyJWT>=2.8" \
      fastapi "uvicorn[standard]" python-multipart argon2-cffi google-auth) && \
    pip install --no-cache-dir "agno[os]>=3.3.6,<3.4"

# pytest na imagem: o agente valida os projetos registrados rodando os testes
# deles, e instalar na camada gravável some a cada rebuild/recreate (sprint 82).
RUN pip install --no-cache-dir "pytest>=8,<10"

# Instala Chromium e bibliotecas de sistema necessárias às browser tools.
RUN python -m playwright install --with-deps chromium

# Claude Code oficial, opcional: vazio não instala. O login é feito pelo dono em
# Configurações; a credencial fica em BAUER_HOME/claude-code, nunca na imagem.
ARG CLAUDE_CODE_VERSION=""
RUN if [ -n "$CLAUDE_CODE_VERSION" ]; then \
      apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && \
      rm -rf /var/lib/apt/lists/* && \
      curl -fsSL https://claude.ai/install.sh -o /tmp/claude-install.sh && \
      bash /tmp/claude-install.sh "$CLAUDE_CODE_VERSION" && rm /tmp/claude-install.sh && \
      ln -s /root/.local/bin/claude /usr/local/bin/claude && claude --version; \
    fi

# Finanças (Yahoo Finance, só leitura), opcional: vazio não instala. Com o pacote,
# o chat ganha cotações, balanços e notícias. Dados não oficiais, para uso pessoal.
ARG YFINANCE_VERSION=""
RUN if [ -n "$YFINANCE_VERSION" ]; then pip install --no-cache-dir "yfinance==$YFINANCE_VERSION"; fi

# Código da aplicação (após deps — muda mais frequentemente)
COPY bauer/ ./bauer/

# Instala o pacote local (rápido — deps já estão no cache)
RUN pip install --no-cache-dir -e ".[server]" --no-deps

# Script de inicialização: sobe Ollama em bg, baixa modelo, inicia bauer serve
COPY start.sh /start.sh
RUN chmod +x /start.sh

# Volumes persistentes
VOLUME ["/app/workspace", "/app/memory", "/app/logs"]

# Modelos Ollama ficam aqui — montar como volume para persistir entre rebuilds
VOLUME ["/root/.ollama"]

# Porta padrão do bauer serve
EXPOSE 8000
EXPOSE 1455

ENV PYTHONUNBUFFERED=1
CMD ["/start.sh"]
