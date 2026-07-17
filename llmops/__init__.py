"""llmops-observability — app de LLM instrumentado ponta a ponta.

Observabilidade (traces, métricas e logs com os sinais próprios de LLM),
roteamento barato/caro com fallback, SLO com alerta por taxa de queima e
deploy conteinerizado. Mock-first: roda sem API key, no CI e na demo.
"""
from __future__ import annotations

__version__ = "0.1.0"
