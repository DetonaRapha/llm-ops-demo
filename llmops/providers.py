"""Provedores de modelo. Mock-first: o default roda sem rede nem API key.

O ``ModelProvider`` recebe o ``model`` na chamada (o roteador escolhe qual)
para espelhar os SDKs reais, onde o modelo é parâmetro da requisição. Isso
mantém um único provedor capaz de atender à rota barata e à cara, e deixa o
fallback ser só "chama de novo com o outro modelo".
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .config import MODEL_BASE_LATENCY_MS, MODEL_PRICING, Settings


class ProviderError(RuntimeError):
    """Falha na chamada ao modelo (erro do provedor ou timeout). Dispara fallback."""


@dataclass(frozen=True)
class ModelResult:
    """Resultado normalizado de uma geração, base pros sinais de LLM."""

    text: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    ttft_ms: float
    total_ms: float
    model: str

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@runtime_checkable
class ModelProvider(Protocol):
    def generate(self, prompt: str, contexts: list[str], model: str) -> ModelResult: ...


# ---------------------------------------------------------------------------
# Mock (default, CI e demo)
# ---------------------------------------------------------------------------

def _stable_unit(seed: str) -> float:
    """Valor determinístico em [0, 1) a partir de uma string.

    Sem ``random``: mesma entrada, mesma saída. É o que torna o mock
    reprodutível no CI e nos testes (sem flakiness).
    """
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def estimate_tokens(text: str) -> int:
    """Aproximação de ~4 caracteres por token — suficiente pro mock."""
    return max(1, len(text) // 4)


def _mock_answer(model: str, prompt: str) -> str:
    return (
        f"[resposta sintética de {model}] Orientação geral de saúde para a "
        f"pergunta recebida. Conteúdo de demonstração, sem valor clínico."
    )


class MockProvider:
    """Provedor determinístico que simula tokens, custo e latência.

    ``failing_models`` faz a geração levantar ``ProviderError`` para os modelos
    listados — é como os testes exercitam o fallback sem tocar em rede.
    """

    system = "mock"

    def __init__(
        self,
        pricing: dict[str, tuple[float, float]] | None = None,
        *,
        failing_models: set[str] | None = None,
        base_latency_ms: dict[str, float] | None = None,
    ) -> None:
        self.pricing = pricing or MODEL_PRICING
        self.failing_models = set(failing_models or ())
        self.base_latency_ms = base_latency_ms or MODEL_BASE_LATENCY_MS

    def generate(self, prompt: str, contexts: list[str], model: str) -> ModelResult:
        if model in self.failing_models:
            raise ProviderError(f"modelo {model} indisponível (mock)")
        if model not in self.pricing:
            raise ProviderError(f"modelo desconhecido: {model}")

        contexts = contexts or []
        prompt_tokens = estimate_tokens(prompt) + sum(estimate_tokens(c) for c in contexts)

        # Resposta proporcional ao prompt, com variação determinística por (modelo, prompt).
        jitter = _stable_unit(f"{model}:{prompt}")
        completion_tokens = max(16, int(prompt_tokens * (0.4 + 0.6 * jitter)))

        in_price, out_price = self.pricing[model]
        cost_usd = (prompt_tokens * in_price + completion_tokens * out_price) / 1_000_000

        base = self.base_latency_ms.get(model, 300.0)
        ttft_ms = base * (0.5 + jitter)  # primeiro token
        total_ms = ttft_ms + completion_tokens * 0.8 * (0.5 + jitter)  # + "streaming"

        return ModelResult(
            text=_mock_answer(model, prompt),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
            ttft_ms=ttft_ms,
            total_ms=total_ms,
            model=model,
        )


# ---------------------------------------------------------------------------
# Real (atrás de flag e de extra "real"; nunca no caminho de CI/demo)
# ---------------------------------------------------------------------------

# Preços ilustrativos por 1M tokens (entrada, saída). Ajuste conforme o provedor.
_REAL_PRICING: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-opus-4-8": (15.0, 75.0),
}


class RealProvider:
    """Provedor real via Anthropic (import tardio; só ativa com provider=real).

    Mede TTFT de verdade com streaming e lê a contagem de tokens do usage do
    provedor. O ``anthropic`` é dependência opcional (extra ``real``); este
    módulo importa sem ele.
    """

    system = "anthropic"

    def __init__(self, settings: Settings) -> None:
        if not settings.api_key:
            raise ProviderError("LLMOPS_API_KEY ausente para o provedor real")
        try:
            import anthropic  # noqa: PLC0415  (import tardio de dependência opcional)
        except ImportError as exc:  # pragma: no cover - depende do extra "real"
            raise ProviderError("instale o extra 'real' (pip install .[real])") from exc

        self._client = anthropic.Anthropic(api_key=settings.api_key)
        self._pricing = _REAL_PRICING
        self._max_tokens = 1024

    def generate(self, prompt: str, contexts: list[str], model: str) -> ModelResult:  # pragma: no cover
        import time

        system = "\n\n".join(contexts or [])
        start = time.perf_counter()
        ttft_ms: float | None = None
        chunks: list[str] = []
        try:
            with self._client.messages.stream(
                model=model,
                max_tokens=self._max_tokens,
                system=system or None,
                messages=[{"role": "user", "content": prompt}],
            ) as stream:
                for text in stream.text_stream:
                    if ttft_ms is None:
                        ttft_ms = (time.perf_counter() - start) * 1000.0
                    chunks.append(text)
                final = stream.get_final_message()
        except Exception as exc:  # a rede pode falhar/timeout -> fallback
            raise ProviderError(f"falha no provedor real: {exc}") from exc

        total_ms = (time.perf_counter() - start) * 1000.0
        in_tok = final.usage.input_tokens
        out_tok = final.usage.output_tokens
        in_price, out_price = self._pricing.get(model, (0.0, 0.0))
        cost = (in_tok * in_price + out_tok * out_price) / 1_000_000
        return ModelResult(
            text="".join(chunks),
            prompt_tokens=in_tok,
            completion_tokens=out_tok,
            cost_usd=cost,
            ttft_ms=ttft_ms or total_ms,
            total_ms=total_ms,
            model=model,
        )


def build_provider(settings: Settings) -> ModelProvider:
    """Fábrica: mock por padrão, real só com a flag ligada."""
    if settings.provider == "real":
        return RealProvider(settings)
    return MockProvider()
