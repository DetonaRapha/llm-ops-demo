# syntax=docker/dockerfile:1

# ---- Estágio de build: instala o pacote e as dependências num prefixo ----
FROM python:3.12-slim AS builder
WORKDIR /app
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
COPY pyproject.toml README.md ./
COPY llmops ./llmops
RUN pip install --upgrade pip && pip install --prefix=/install .

# ---- Estágio final: runtime enxuto, usuário não-root ----
FROM python:3.12-slim AS runtime
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LLMOPS_HOST=0.0.0.0 \
    LLMOPS_PORT=8080 \
    LLMOPS_PROVIDER=mock \
    LLMOPS_CONSOLE_TRACES=true
WORKDIR /app

# Pacote + dependências vindos do estágio de build.
COPY --from=builder /install /usr/local
# SLOs versionados, lidos em runtime relativo ao WORKDIR.
COPY slo ./slo

# Usuário não-root.
RUN useradd --create-home --uid 10001 appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080

# Health check bate no /healthz sem depender de curl (imagem slim).
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)"

CMD ["python", "-m", "llmops"]
