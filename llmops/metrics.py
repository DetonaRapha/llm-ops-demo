"""Métricas específicas de LLM, além do RED de API.

Latência e custo correlacionam com tokens, não com número de requisição. Por
isso, além de taxa/erro/duração (RED), medimos tokens de entrada e saída, custo
por requisição, TTFT (o primeiro sinal de enfileiramento sob carga) e as
decisões de rota e fallback (pra provar a economia com número).
"""
from __future__ import annotations

from opentelemetry.metrics import Meter

from .providers import ModelResult


class LLMMetrics:
    """Instrumentos de métrica criados a partir de um ``Meter`` injetado."""

    def __init__(self, meter: Meter) -> None:
        # RED do serviço.
        self.requests = meter.create_counter(
            "llm.requests", unit="1", description="Requisições de LLM (taxa e erro por status)."
        )
        self.duration = meter.create_histogram(
            "llm.request.duration", unit="ms", description="Duração total por requisição (p50/p95/p99)."
        )
        # Sinais próprios de LLM.
        self.ttft = meter.create_histogram(
            "llm.ttft", unit="ms", description="Time to first token."
        )
        self.input_tokens = meter.create_histogram(
            "llm.tokens.input", unit="{token}", description="Tokens de entrada por requisição."
        )
        self.output_tokens = meter.create_histogram(
            "llm.tokens.output", unit="{token}", description="Tokens de saída por requisição."
        )
        self.cost = meter.create_counter(
            "llm.cost", unit="USD", description="Custo acumulado em dólares (FinOps)."
        )
        # Roteamento e resiliência.
        self.route_decisions = meter.create_counter(
            "llm.route.decisions", unit="1", description="Decisões de rota por modelo e dificuldade."
        )
        self.fallbacks = meter.create_counter(
            "llm.fallbacks", unit="1", description="Quedas pra alternativa (fallback), por motivo."
        )
        self.cache_lookups = meter.create_counter(
            "llm.cache.lookups", unit="1", description="Consultas de cache, com rótulo de hit."
        )

    def record_route(self, *, model: str, tier: str, difficulty: str) -> None:
        self.route_decisions.add(1, {"model": model, "tier": tier, "difficulty": difficulty})

    def record_fallback(self, *, from_model: str, to_model: str, reason: str) -> None:
        self.fallbacks.add(1, {"from_model": from_model, "to_model": to_model, "reason": reason})

    def record_cache(self, *, hit: bool) -> None:
        self.cache_lookups.add(1, {"hit": str(hit).lower()})

    def record_request(
        self,
        *,
        result: ModelResult | None,
        tier: str,
        status: str,
        cache_hit: bool = False,
    ) -> None:
        """Registra os sinais de uma requisição concluída (ok ou erro)."""
        model = result.model if result else "none"
        self.requests.add(1, {"model": model, "tier": tier, "status": status})
        self.record_cache(hit=cache_hit)
        if result is None:
            return
        common = {"model": model, "tier": tier}
        self.duration.record(result.total_ms, common)
        self.ttft.record(result.ttft_ms, common)
        self.input_tokens.record(result.prompt_tokens, {"model": model})
        self.output_tokens.record(result.completion_tokens, {"model": model})
        self.cost.add(result.cost_usd, common)
