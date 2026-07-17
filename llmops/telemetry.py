"""Setup de OpenTelemetry: tracer, meter, atributos gen_ai.* e conteúdo em evento.

OTel é o plano de dados. Instrumentamos com as convenções GenAI (atributos
``gen_ai.*``) para que o telemetry funcione em qualquer backend — Collector,
Langfuse, Cloud Trace — sem parser custom.

As convenções GenAI são experimentais e se movem rápido. Duas defesas:
1. A versão da semconv está fixada no pyproject (0.65b0).
2. ``semconv_dual_emit`` emite os nomes de token novos e os legados ao mesmo
   tempo, pra telemetry sobreviver à transição de um consumidor pro outro.

Conteúdo (prompt/resposta) nunca vai em atributo de span: vai em evento,
redigido. Atributo é indexado, tem limite de tamanho e vaza PII no backend.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from opentelemetry import metrics, trace
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.metrics import Meter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    MetricReader,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.semconv._incubating.attributes import gen_ai_attributes as _genai
from opentelemetry.trace import Span, Tracer

from .config import Settings
from .redaction import redact

# --- Atributos gen_ai.* (da semconv fixada) ---------------------------------
GEN_AI_SYSTEM = _genai.GEN_AI_SYSTEM
GEN_AI_OPERATION_NAME = _genai.GEN_AI_OPERATION_NAME
GEN_AI_REQUEST_MODEL = _genai.GEN_AI_REQUEST_MODEL
GEN_AI_RESPONSE_MODEL = _genai.GEN_AI_RESPONSE_MODEL
GEN_AI_USAGE_INPUT_TOKENS = _genai.GEN_AI_USAGE_INPUT_TOKENS
GEN_AI_USAGE_OUTPUT_TOKENS = _genai.GEN_AI_USAGE_OUTPUT_TOKENS
GEN_AI_RESPONSE_FINISH_REASONS = _genai.GEN_AI_RESPONSE_FINISH_REASONS
# Nomes legados, para a dupla emissão durante a transição da semconv.
GEN_AI_USAGE_PROMPT_TOKENS_LEGACY = _genai.GEN_AI_USAGE_PROMPT_TOKENS
GEN_AI_USAGE_COMPLETION_TOKENS_LEGACY = _genai.GEN_AI_USAGE_COMPLETION_TOKENS

# --- Atributos próprios do serviço (namespace llm.*) ------------------------
LLM_ROUTE_TIER = "llm.route.tier"  # cheap | expensive
LLM_ROUTE_DIFFICULTY = "llm.route.difficulty"  # easy | hard
LLM_ROUTE_MODEL = "llm.route.model"
LLM_FALLBACK = "llm.fallback"  # bool: houve queda pra alternativa
LLM_FALLBACK_FROM = "llm.fallback.from"
LLM_COST_USD = "llm.cost_usd"
LLM_TTFT_MS = "llm.ttft_ms"
LLM_CACHE_HIT = "llm.cache.hit"
LLM_CORRELATION_ID = "llm.correlation_id"
LLM_CONTEXT_COUNT = "llm.context.count"

# Nomes de evento de conteúdo (convenção GenAI).
EVENT_USER_MESSAGE = "gen_ai.user.message"
EVENT_SYSTEM_MESSAGE = "gen_ai.system.message"
EVENT_CHOICE = "gen_ai.choice"


@dataclass
class Telemetry:
    """Handles de telemetria injetáveis (permite in-memory no teste)."""

    tracer_provider: TracerProvider
    meter_provider: MeterProvider
    tracer: Tracer
    meter: Meter

    def shutdown(self) -> None:
        self.tracer_provider.shutdown()
        self.meter_provider.shutdown()


def build_resource(settings: Settings) -> Resource:
    return Resource.create(
        {
            "service.name": settings.service_name,
            "service.version": settings.service_version,
            "deployment.environment": settings.environment,
        }
    )


def _split_otlp(base: str, signal: str) -> str:
    base = base.rstrip("/")
    suffix = f"/v1/{signal}"
    return base if base.endswith(suffix) else f"{base}{suffix}"


def configure_telemetry(
    settings: Settings,
    *,
    span_exporter: SpanExporter | None = None,
    metric_reader: MetricReader | None = None,
    set_global: bool = True,
) -> Telemetry:
    """Monta tracer e meter providers.

    - Sem argumentos extras: console (se ligado) + OTLP (se houver endpoint)
      para traces, e Prometheus (+ OTLP) para métricas.
    - Com ``span_exporter``/``metric_reader``: usa os injetados (o teste passa
      os in-memory, sem rede e sem tocar no registry global do Prometheus).
    """
    resource = build_resource(settings)

    tracer_provider = TracerProvider(resource=resource)
    if span_exporter is not None:
        tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    else:
        if settings.console_traces:
            tracer_provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
        if settings.otlp_endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            tracer_provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=_split_otlp(settings.otlp_endpoint, "traces")))
            )

    readers: list[MetricReader] = []
    if metric_reader is not None:
        readers.append(metric_reader)
    else:
        readers.append(PrometheusMetricReader())
        if settings.otlp_endpoint:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

            readers.append(
                PeriodicExportingMetricReader(
                    OTLPMetricExporter(endpoint=_split_otlp(settings.otlp_endpoint, "metrics"))
                )
            )
    meter_provider = MeterProvider(resource=resource, metric_readers=readers)

    if set_global:
        trace.set_tracer_provider(tracer_provider)
        metrics.set_meter_provider(meter_provider)

    return Telemetry(
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
        tracer=tracer_provider.get_tracer("llmops", instrumenting_library_version="0.1.0"),
        meter=meter_provider.get_meter("llmops", version="0.1.0"),
    )


def set_model_span_attributes(
    span: Span,
    *,
    system: str,
    request_model: str,
    response_model: str,
    input_tokens: int,
    output_tokens: int,
    finish_reasons: Iterable[str],
    dual_emit: bool,
) -> None:
    """Escreve os atributos gen_ai.* no span do modelo (sem conteúdo)."""
    span.set_attribute(GEN_AI_SYSTEM, system)
    span.set_attribute(GEN_AI_OPERATION_NAME, "chat")
    span.set_attribute(GEN_AI_REQUEST_MODEL, request_model)
    span.set_attribute(GEN_AI_RESPONSE_MODEL, response_model)
    span.set_attribute(GEN_AI_USAGE_INPUT_TOKENS, input_tokens)
    span.set_attribute(GEN_AI_USAGE_OUTPUT_TOKENS, output_tokens)
    span.set_attribute(GEN_AI_RESPONSE_FINISH_REASONS, list(finish_reasons))
    if dual_emit:
        span.set_attribute(GEN_AI_USAGE_PROMPT_TOKENS_LEGACY, input_tokens)
        span.set_attribute(GEN_AI_USAGE_COMPLETION_TOKENS_LEGACY, output_tokens)


def record_input_content(span: Span, *, system: str, prompt: str, contexts: list[str]) -> None:
    """Prompt e contextos em evento de span, sempre redigidos. Nunca em atributo."""
    for ctx in contexts:
        span.add_event(EVENT_SYSTEM_MESSAGE, {GEN_AI_SYSTEM: system, "content": redact(ctx)})
    span.add_event(EVENT_USER_MESSAGE, {GEN_AI_SYSTEM: system, "content": redact(prompt)})


def record_output_content(span: Span, *, system: str, text: str, finish_reason: str = "stop") -> None:
    """Resposta em evento de span, redigida."""
    span.add_event(
        EVENT_CHOICE,
        {GEN_AI_SYSTEM: system, "index": 0, "finish_reason": finish_reason, "content": redact(text)},
    )
