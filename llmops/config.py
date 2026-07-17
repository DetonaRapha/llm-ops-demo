"""Configuração por variável de ambiente e catálogo de modelos.

Toda a config vem de env (prefixo ``LLMOPS_``), com suporte a ``.env`` local.
Segredo (API key) nunca mora aqui nem no schema: entra por env/Secret Manager.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

# Catálogo de modelos do mock: id -> (preço de entrada, preço de saída) em US$/1M tokens.
# Números sintéticos, mas na ordem de grandeza real de um modelo barato e um caro,
# pra economia de roteamento aparecer com significado.
MODEL_PRICING: dict[str, tuple[float, float]] = {
    "mock-cheap": (0.25, 1.25),
    "mock-expensive": (15.0, 75.0),
}

# Latência-base simulada por modelo (ms). O caro é mais lento: modelo maior.
MODEL_BASE_LATENCY_MS: dict[str, float] = {
    "mock-cheap": 120.0,
    "mock-expensive": 700.0,
}

CHEAP_MODEL = "mock-cheap"
EXPENSIVE_MODEL = "mock-expensive"


class Settings(BaseSettings):
    """Configuração do serviço. Tudo sobrescrevível por env ``LLMOPS_*``."""

    model_config = SettingsConfigDict(
        env_prefix="LLMOPS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        protected_namespaces=(),
    )

    # Identidade do serviço (vira Resource do OTel).
    service_name: str = "llmops-observability"
    service_version: str = "0.1.0"
    environment: str = "dev"

    # Servidor
    host: str = "0.0.0.0"
    port: int = 8080

    # Provedor de modelo: "mock" (default, sem key) | "real" (atrás de flag).
    provider: str = "mock"

    # Telemetria
    otlp_endpoint: str | None = None  # ex.: http://localhost:4318 (Collector/Langfuse)
    console_traces: bool = True  # sem OTLP, spans saem no console pra demo local
    semconv_dual_emit: bool = True  # emite atributos de token novos e legados
    capture_content: bool = True  # prompt/resposta em evento de span (redigidos)

    # Roteamento
    difficulty_char_threshold: int = 280
    request_timeout_s: float = 8.0

    # Provedor real (só quando provider == "real")
    real_provider_kind: str = "anthropic"  # anthropic | openai | vertex
    real_cheap_model: str = "claude-haiku-4-5"
    real_expensive_model: str = "claude-opus-4-8"
    api_key: str | None = None  # via env/Secret Manager, jamais no código

    # SLO versionado em arquivo, não em código.
    slo_path: str = "slo/objectives.yaml"


@lru_cache
def get_settings() -> Settings:
    """Instância única de Settings (cacheada)."""
    return Settings()
