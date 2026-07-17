"""Roteamento por dificuldade: modelo barato pro fácil, caro pro difícil.

A heurística é de propósito simples e determinística (tamanho + marcadores de
complexidade), pra rota ser reprodutível no teste. Em produção, isso pode virar
um classificador pequeno sem mudar o resto: a interface é ``choose`` devolvendo
um id de modelo. O fallback (queda pra alternativa) mora em app.py, junto do
span, mas os modelos candidatos vêm daqui.
"""
from __future__ import annotations

from typing import Protocol

from .config import CHEAP_MODEL, EXPENSIVE_MODEL, Settings

# Marcadores de complexidade típicos do domínio de saúde. Presença -> caro.
_HARD_MARKERS: tuple[str, ...] = (
    "diagnóstico",
    "diagnostico",
    "interação",
    "interacao",
    "posologia",
    "contraindica",
    "diferencial",
    "compare",
    "comparar",
    "explique por que",
    "passo a passo",
)


class Router(Protocol):
    def choose(self, prompt: str, metadata: dict) -> str: ...


class HeuristicRouter:
    """Roteador barato/caro por tamanho e marcadores de complexidade."""

    def __init__(
        self,
        settings: Settings,
        *,
        cheap_model: str = CHEAP_MODEL,
        expensive_model: str = EXPENSIVE_MODEL,
    ) -> None:
        self.threshold = settings.difficulty_char_threshold
        self.cheap_model = cheap_model
        self.expensive_model = expensive_model

    def assess(self, prompt: str, metadata: dict | None = None) -> str:
        """Devolve "easy" ou "hard". ``metadata['difficulty']`` sobrescreve."""
        metadata = metadata or {}
        override = metadata.get("difficulty")
        if override in {"easy", "hard"}:
            return override

        text = prompt.lower()
        if len(prompt) > self.threshold:
            return "hard"
        if prompt.count("?") > 1:
            return "hard"
        if any(marker in text for marker in _HARD_MARKERS):
            return "hard"
        return "easy"

    def choose(self, prompt: str, metadata: dict | None = None) -> str:
        return self.expensive_model if self.assess(prompt, metadata) == "hard" else self.cheap_model

    def tier(self, model: str) -> str:
        return "expensive" if model == self.expensive_model else "cheap"

    def fallback_model(self, model: str) -> str:
        """Alternativa em caso de erro/timeout: o outro modelo do par."""
        return self.cheap_model if model == self.expensive_model else self.expensive_model
