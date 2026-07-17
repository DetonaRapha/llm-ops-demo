"""Redação de PII para log e para o conteúdo que vai em evento de span.

Princípio: falha fechada. É melhor redigir a mais (um número de exame vira
``[REDACTED]``) do que vazar um CPF no backend de observabilidade. A redação
in-app é defesa em profundidade; a linha de frente é o Collector, que pode
redigir ou descartar o evento sem tocar no serviço (ver deploy/cloud-run.md).

Domínio de saúde sintético: os padrões cobrem e-mail, telefone, CPF, CNPJ,
cartão SUS e cartão de crédito. Nome próprio exige NER e fica fora do escopo —
está anotado como limitação no README.
"""
from __future__ import annotations

import logging
import re

REDACTED = "[REDACTED]"

# Ordem importa: padrões mais específicos primeiro, o cartão genérico por último
# (ele é um "pega tudo" de sequências longas de dígitos).
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("[EMAIL]", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("[CPF]", re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b")),
    ("[CNPJ]", re.compile(r"\b\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}\b")),
    ("[CARTAO_SUS]", re.compile(r"\b\d{3}\s?\d{4}\s?\d{4}\s?\d{4}\b")),
    ("[TELEFONE]", re.compile(r"\b(?:\+?55\s?)?(?:\(?\d{2}\)?[\s-]?)?\d{4,5}-?\d{4}\b")),
    ("[CARTAO]", re.compile(r"\b(?:\d[ -]?){13,16}\b")),
)


def redact(value: object) -> str | None:
    """Devolve o texto com os padrões de PII substituídos por rótulos.

    Aceita qualquer objeto (converte pra str). ``None`` passa reto como ``None``.
    """
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    for placeholder, pattern in _PATTERNS:
        text = pattern.sub(placeholder, text)
    return text


def contains_pii(text: str) -> bool:
    """True se algum padrão de PII casa no texto. Útil em teste e guardrail."""
    return any(pattern.search(text) for _, pattern in _PATTERNS)


class RedactingLogFilter(logging.Filter):
    """Filtro que redige PII da mensagem e dos args de todo log record.

    Instalado no handler raiz em app.configure_logging, garante que nenhum log
    estruturado saia com PII, mesmo que o código esqueça de redigir na origem.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: redact(v) if isinstance(v, str) else v for k, v in record.args.items()}
            else:
                record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        return True
