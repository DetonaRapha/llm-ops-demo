"""O serviço: endpoint de resposta instrumentado, /metrics, /healthz, /readyz, /slo.

Cada requisição vira um trace com spans encadeados (recuperação, roteamento,
chamada de modelo, guardrail). ``answer_request`` é a orquestração pura, sem
FastAPI, pra o teste exercê-la com exportadores em memória, sem rede.
"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import asdict, dataclass

from fastapi import FastAPI, HTTPException, Response
from opentelemetry.trace import Status, StatusCode, Tracer
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from .config import Settings, get_settings
from .metrics import LLMMetrics
from .providers import ModelProvider, ModelResult, ProviderError, build_provider
from .redaction import RedactingLogFilter, contains_pii
from .router import HeuristicRouter, Router
from .slo import Objectives, load_objectives
from .telemetry import (
    GEN_AI_OPERATION_NAME,
    GEN_AI_REQUEST_MODEL,
    GEN_AI_SYSTEM,
    LLM_CONTEXT_COUNT,
    LLM_CORRELATION_ID,
    LLM_COST_USD,
    LLM_FALLBACK,
    LLM_FALLBACK_FROM,
    LLM_ROUTE_DIFFICULTY,
    LLM_ROUTE_MODEL,
    LLM_ROUTE_TIER,
    LLM_TTFT_MS,
    Telemetry,
    configure_telemetry,
    record_input_content,
    record_output_content,
    set_model_span_attributes,
)


class ModelUnavailable(RuntimeError):
    """Primário e fallback falharam. Vira HTTP 502."""


# --- Log estruturado (JSON) com redação e correlação de trace ---------------

class JsonLogFormatter(logging.Formatter):
    """Formata cada log como uma linha JSON, com trace id e id de correlação."""

    _EXTRA_KEYS = (
        "correlation_id", "trace_id", "span_id", "model", "tier", "difficulty",
        "prompt_tokens", "completion_tokens", "cost_usd", "total_ms", "ttft_ms",
        "status", "fallback", "slo_path",
    )

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in self._EXTRA_KEYS:
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(settings: Settings) -> logging.Logger:
    """Handler único, JSON, com o filtro de redação de PII no caminho de todo log."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    handler.addFilter(RedactingLogFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    return logging.getLogger("llmops")


# --- Orquestração pura (sem framework) --------------------------------------

@dataclass
class AnswerOutcome:
    text: str
    model: str
    tier: str
    difficulty: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    ttft_ms: float
    total_ms: float
    used_fallback: bool
    correlation_id: str
    trace_id: str


def _retrieve_context(prompt: str, contexts: list[str]) -> list[str]:
    """Recuperação mock: usa os contextos dados ou um trecho sintético."""
    if contexts:
        return contexts
    return ["Base de conhecimento sintética de saúde (demo, sem valor clínico)."]


def _call_model(
    tracer: Tracer,
    provider: ModelProvider,
    prompt: str,
    contexts: list[str],
    model: str,
    settings: Settings,
    system: str,
) -> ModelResult:
    """Span do modelo: atributos gen_ai.*, conteúdo em evento redigido."""
    with tracer.start_as_current_span(f"chat {model}") as span:
        span.set_attribute(GEN_AI_SYSTEM, system)
        span.set_attribute(GEN_AI_OPERATION_NAME, "chat")
        span.set_attribute(GEN_AI_REQUEST_MODEL, model)
        if settings.capture_content:
            record_input_content(span, system=system, prompt=prompt, contexts=contexts)
        try:
            result = provider.generate(prompt, contexts, model)
        except ProviderError as exc:
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            span.record_exception(exc)
            raise
        set_model_span_attributes(
            span,
            system=system,
            request_model=model,
            response_model=result.model,
            input_tokens=result.prompt_tokens,
            output_tokens=result.completion_tokens,
            finish_reasons=["stop"],
            dual_emit=settings.semconv_dual_emit,
        )
        span.set_attribute(LLM_COST_USD, result.cost_usd)
        span.set_attribute(LLM_TTFT_MS, result.ttft_ms)
        if settings.capture_content:
            record_output_content(span, system=system, text=result.text)
        return result


def answer_request(
    *,
    prompt: str,
    contexts: list[str] | None = None,
    metadata: dict | None = None,
    correlation_id: str | None = None,
    tracer: Tracer,
    metrics: LLMMetrics,
    router: Router,
    provider: ModelProvider,
    settings: Settings,
    logger: logging.Logger,
) -> AnswerOutcome:
    """Uma requisição -> um trace com recuperação, rota, modelo e guardrail."""
    contexts = list(contexts or [])
    metadata = metadata or {}
    correlation_id = correlation_id or uuid.uuid4().hex
    system = getattr(provider, "system", "unknown")

    with tracer.start_as_current_span("llm.request") as root:
        trace_id = format(root.get_span_context().trace_id, "032x")
        root.set_attribute(LLM_CORRELATION_ID, correlation_id)

        # 1) Recuperação de contexto
        with tracer.start_as_current_span("retrieve_context") as rspan:
            retrieved = _retrieve_context(prompt, contexts)
            rspan.set_attribute(LLM_CONTEXT_COUNT, len(retrieved))

        # 2) Roteamento
        with tracer.start_as_current_span("route") as route_span:
            difficulty = router.assess(prompt, metadata)
            model = router.choose(prompt, metadata)
            tier = router.tier(model)
            route_span.set_attribute(LLM_ROUTE_DIFFICULTY, difficulty)
            route_span.set_attribute(LLM_ROUTE_MODEL, model)
            route_span.set_attribute(LLM_ROUTE_TIER, tier)
        metrics.record_route(model=model, tier=tier, difficulty=difficulty)

        # 3) Chamada de modelo com fallback
        used_fallback = False
        try:
            result = _call_model(tracer, provider, prompt, retrieved, model, settings, system)
        except ProviderError:
            fallback = router.fallback_model(model)
            used_fallback = True
            metrics.record_fallback(from_model=model, to_model=fallback, reason="provider_error")
            root.add_event("llm.fallback", {LLM_FALLBACK_FROM: model, "to": fallback, "reason": "provider_error"})
            try:
                result = _call_model(tracer, provider, prompt, retrieved, fallback, settings, system)
            except ProviderError as exc:
                metrics.record_request(result=None, tier=tier, status="error")
                root.set_attribute(LLM_FALLBACK, True)
                root.set_status(Status(StatusCode.ERROR, "primário e fallback falharam"))
                logger.error(
                    "requisição falhou",
                    extra={"correlation_id": correlation_id, "trace_id": trace_id, "status": "error", "fallback": True},
                )
                raise ModelUnavailable("modelo primário e alternativa indisponíveis") from exc
            model = fallback
            tier = router.tier(fallback)

        # 4) Guardrail (opcional): só sinaliza, não bloqueia na demo.
        with tracer.start_as_current_span("guardrail") as gspan:
            gspan.set_attribute("llm.guardrail.pii_in_output", contains_pii(result.text))

        root.set_attribute(LLM_FALLBACK, used_fallback)
        root.set_attribute(LLM_COST_USD, result.cost_usd)
        root.set_attribute(LLM_TTFT_MS, result.ttft_ms)
        metrics.record_request(result=result, tier=tier, status="ok", cache_hit=False)

        logger.info(
            "requisição concluída",
            extra={
                "correlation_id": correlation_id,
                "trace_id": trace_id,
                "model": model,
                "tier": tier,
                "difficulty": difficulty,
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "cost_usd": round(result.cost_usd, 8),
                "total_ms": round(result.total_ms, 2),
                "ttft_ms": round(result.ttft_ms, 2),
                "status": "ok",
                "fallback": used_fallback,
            },
        )

        return AnswerOutcome(
            text=result.text,
            model=model,
            tier=tier,
            difficulty=difficulty,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            cost_usd=result.cost_usd,
            ttft_ms=result.ttft_ms,
            total_ms=result.total_ms,
            used_fallback=used_fallback,
            correlation_id=correlation_id,
            trace_id=trace_id,
        )


# --- API (FastAPI) ----------------------------------------------------------

class AnswerRequestBody(BaseModel):
    prompt: str = Field(..., min_length=1)
    contexts: list[str] = Field(default_factory=list)
    metadata: dict = Field(default_factory=dict)
    correlation_id: str | None = None


class AnswerResponseBody(BaseModel):
    text: str
    model: str
    tier: str
    difficulty: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    ttft_ms: float
    total_ms: float
    used_fallback: bool
    correlation_id: str
    trace_id: str


def create_app(settings: Settings | None = None, *, telemetry: Telemetry | None = None) -> FastAPI:
    settings = settings or get_settings()
    logger = configure_logging(settings)
    telemetry = telemetry or configure_telemetry(settings)
    provider = build_provider(settings)
    router = HeuristicRouter(settings)
    llm_metrics = LLMMetrics(telemetry.meter)

    objectives: Objectives | None
    try:
        objectives = load_objectives(settings.slo_path)
    except FileNotFoundError:
        objectives = None
        logger.warning("arquivo de SLO não encontrado", extra={"slo_path": settings.slo_path})

    app = FastAPI(title="llmops-observability", version=settings.service_version)
    app.state.settings = settings
    app.state.telemetry = telemetry
    app.state.metrics = llm_metrics

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict:
        ready = settings.provider == "mock" or bool(settings.api_key)
        if not ready:
            raise HTTPException(status_code=503, detail="provedor real sem API key")
        return {"status": "ready", "provider": settings.provider}

    @app.get("/metrics")
    def prometheus_metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/slo")
    def slo() -> dict:
        if objectives is None:
            raise HTTPException(status_code=404, detail="SLOs não configurados")
        return asdict(objectives)

    @app.post("/v1/answer", response_model=AnswerResponseBody)
    def answer(body: AnswerRequestBody) -> AnswerResponseBody:
        try:
            outcome = answer_request(
                prompt=body.prompt,
                contexts=body.contexts,
                metadata=body.metadata,
                correlation_id=body.correlation_id,
                tracer=telemetry.tracer,
                metrics=llm_metrics,
                router=router,
                provider=provider,
                settings=settings,
                logger=logger,
            )
        except ModelUnavailable as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return AnswerResponseBody(**asdict(outcome))

    return app
