"""Avaliador de SLO e lógica de taxa de queima (burn rate).

Não é threshold estático: é alvo de confiabilidade com orçamento de erro e
alerta por taxa de queima em janela dupla (o padrão de SRE do Google). Um
alerta de queima só dispara quando a janela curta E a longa passam do limiar —
janela longa evita alarme falso de pico curto, janela curta garante reação
rápida a incidente real.

Os SLOs moram em ``slo/objectives.yaml`` (versionado), nunca hardcoded. Em
produção, as regras de gravação e o disparo rodam no Prometheus/Cloud
Monitoring; aqui está a lógica, provada por teste.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class BurnRateWindow:
    short_window: str
    long_window: str
    threshold: float


@dataclass(frozen=True)
class SLO:
    name: str
    sli: str
    window: str
    target: float | None = None  # SLI de razão (ex.: disponibilidade)
    target_ms: float | None = None  # SLI de latência (ex.: p95)


@dataclass(frozen=True)
class ErrorBudgetPolicy:
    burn_rate_alerts: tuple[BurnRateWindow, ...]


@dataclass(frozen=True)
class Objectives:
    version: int
    slos: tuple[SLO, ...]
    error_budget_policy: ErrorBudgetPolicy

    def get(self, name: str) -> SLO:
        for slo in self.slos:
            if slo.name == name:
                return slo
        raise KeyError(name)


def load_objectives(path: str | Path) -> Objectives:
    """Carrega e valida o arquivo de objetivos."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    slos = tuple(
        SLO(
            name=item["name"],
            sli=item["sli"],
            window=item["window"],
            target=item.get("target"),
            target_ms=item.get("target_ms"),
        )
        for item in data["slos"]
    )
    alerts = tuple(
        BurnRateWindow(
            short_window=a["short_window"],
            long_window=a["long_window"],
            threshold=float(a["threshold"]),
        )
        for a in data["error_budget_policy"]["burn_rate_alerts"]
    )
    return Objectives(
        version=int(data.get("version", 1)),
        slos=slos,
        error_budget_policy=ErrorBudgetPolicy(burn_rate_alerts=alerts),
    )


# --- Orçamento de erro e taxa de queima -------------------------------------

def error_budget(target: float) -> float:
    """Fração do orçamento de erro. Alvo 0.99 -> orçamento de 1%."""
    return max(0.0, 1.0 - target)


def burn_rate(error_rate: float, target: float) -> float:
    """Quantas vezes o orçamento está sendo consumido.

    ``error_rate / (1 - target)``: alvo 0.99 (orçamento 1%) e erro de 14.4%
    dão taxa de 14.4 — o limiar clássico de queima rápida.
    """
    budget = error_budget(target)
    if budget <= 0:
        return float("inf") if error_rate > 0 else 0.0
    return error_rate / budget


@dataclass(frozen=True)
class BurnAlertStatus:
    short_window: str
    long_window: str
    threshold: float
    short_burn: float
    long_burn: float
    firing: bool


def evaluate_burn_alerts(
    policy: ErrorBudgetPolicy,
    target: float,
    window_error_rates: dict[str, float],
) -> list[BurnAlertStatus]:
    """Para cada alerta, dispara quando janela curta E longa passam do limiar.

    ``window_error_rates`` mapeia rótulo de janela ("5m", "1h", ...) -> taxa de
    erro observada. Janelas sem dado são puladas.
    """
    results: list[BurnAlertStatus] = []
    for alert in policy.burn_rate_alerts:
        short_rate = window_error_rates.get(alert.short_window)
        long_rate = window_error_rates.get(alert.long_window)
        if short_rate is None or long_rate is None:
            continue
        short_burn = burn_rate(short_rate, target)
        long_burn = burn_rate(long_rate, target)
        firing = short_burn >= alert.threshold and long_burn >= alert.threshold
        results.append(
            BurnAlertStatus(
                short_window=alert.short_window,
                long_window=alert.long_window,
                threshold=alert.threshold,
                short_burn=short_burn,
                long_burn=long_burn,
                firing=firing,
            )
        )
    return results


# --- Avaliação de objetivo (breach de threshold) ----------------------------

@dataclass(frozen=True)
class SLOStatus:
    name: str
    kind: str  # "ratio" | "latency"
    sli_value: float
    target: float
    breached: bool


def evaluate_objective(slo: SLO, sli_value: float) -> SLOStatus:
    """Compara o valor do SLI ao alvo do SLO. Latência: maior é pior."""
    if slo.target_ms is not None:
        return SLOStatus(slo.name, "latency", sli_value, slo.target_ms, sli_value > slo.target_ms)
    if slo.target is not None:
        return SLOStatus(slo.name, "ratio", sli_value, slo.target, sli_value < slo.target)
    raise ValueError(f"SLO '{slo.name}' sem target nem target_ms")
