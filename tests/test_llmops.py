"""Testes mock-first, sem rede, com exportadores em memória.

Provam o que a spec pede: trace correto, métricas emitidas, roteamento
determinístico, fallback, PII fora de atributo, queima de SLO e forma do
Dockerfile. Tudo roda no CI sem API key.
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from llmops import slo as slo_mod
from llmops.app import ModelUnavailable, answer_request
from llmops.config import CHEAP_MODEL, EXPENSIVE_MODEL, Settings
from llmops.metrics import LLMMetrics
from llmops.providers import MockProvider
from llmops.router import HeuristicRouter
from llmops.telemetry import (
    GEN_AI_REQUEST_MODEL,
    GEN_AI_SYSTEM,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    configure_telemetry,
)

ROOT = Path(__file__).resolve().parent.parent
SLO_PATH = ROOT / "slo" / "objectives.yaml"

_logger = logging.getLogger("test")

EASY_PROMPT = "O que é febre?"
HARD_PROMPT = "Faça o diagnóstico diferencial entre dengue e zika, com posologia detalhada."


def _settings(**over) -> Settings:
    base = dict(
        console_traces=False,
        capture_content=True,
        provider="mock",
        environment="test",
        slo_path=str(SLO_PATH),
    )
    base.update(over)
    return Settings(**base)


@pytest.fixture
def h():
    settings = _settings()
    reader = InMemoryMetricReader()
    exporter = InMemorySpanExporter()
    tele = configure_telemetry(settings, span_exporter=exporter, metric_reader=reader, set_global=False)
    yield SimpleNamespace(
        tracer=tele.tracer,
        metrics=LLMMetrics(tele.meter),
        reader=reader,
        exporter=exporter,
        router=HeuristicRouter(settings),
        provider=MockProvider(),
        settings=settings,
    )
    tele.shutdown()


def _run(h, prompt, *, provider=None, metadata=None):
    return answer_request(
        prompt=prompt,
        metadata=metadata,
        tracer=h.tracer,
        metrics=h.metrics,
        router=h.router,
        provider=provider or h.provider,
        settings=h.settings,
        logger=_logger,
    )


def _metrics_by_name(reader: InMemoryMetricReader) -> dict:
    out = {}
    data = reader.get_metrics_data()
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                out[m.name] = m
    return out


# 1) Trace correto ----------------------------------------------------------

def test_trace_tem_spans_e_atributos_gen_ai(h):
    _run(h, EASY_PROMPT)
    spans = h.exporter.get_finished_spans()
    names = [s.name for s in spans]
    assert "llm.request" in names
    assert "retrieve_context" in names
    assert "route" in names
    assert any(n.startswith("chat ") for n in names)

    chat = next(s for s in spans if s.name.startswith("chat "))
    attrs = dict(chat.attributes)
    assert attrs[GEN_AI_SYSTEM] == "mock"
    assert attrs[GEN_AI_REQUEST_MODEL] == CHEAP_MODEL
    assert attrs[GEN_AI_USAGE_INPUT_TOKENS] > 0
    assert attrs[GEN_AI_USAGE_OUTPUT_TOKENS] > 0


# 2) Métricas emitidas ------------------------------------------------------

def test_metricas_latencia_tokens_custo_rota(h):
    _run(h, EASY_PROMPT)
    m = _metrics_by_name(h.reader)
    for name in (
        "llm.requests",
        "llm.request.duration",
        "llm.ttft",
        "llm.tokens.input",
        "llm.tokens.output",
        "llm.cost",
        "llm.route.decisions",
    ):
        assert name in m, f"faltou métrica {name}"

    assert sum(dp.count for dp in m["llm.request.duration"].data.data_points) == 1
    assert sum(dp.value for dp in m["llm.cost"].data.data_points) > 0
    assert sum(dp.value for dp in m["llm.route.decisions"].data.data_points) == 1


# 3) Roteamento determinístico ----------------------------------------------

def test_roteamento_facil_barato_dificil_caro(h):
    easy = _run(h, EASY_PROMPT)
    assert easy.difficulty == "easy"
    assert easy.model == CHEAP_MODEL

    hard = _run(h, HARD_PROMPT)
    assert hard.difficulty == "hard"
    assert hard.model == EXPENSIVE_MODEL


def test_roteamento_e_deterministico(h):
    for _ in range(5):
        assert h.router.choose(EASY_PROMPT) == CHEAP_MODEL
        assert h.router.choose(HARD_PROMPT) == EXPENSIVE_MODEL


# 4) Fallback ---------------------------------------------------------------

def test_fallback_cai_pra_alternativa_e_registra(h):
    provider = MockProvider(failing_models={EXPENSIVE_MODEL})
    out = _run(h, HARD_PROMPT, provider=provider)  # rota escolhe o caro, que falha
    assert out.used_fallback is True
    assert out.model == CHEAP_MODEL

    m = _metrics_by_name(h.reader)
    assert "llm.fallbacks" in m
    assert sum(dp.value for dp in m["llm.fallbacks"].data.data_points) == 1


def test_fallback_ambos_falham_levanta_502(h):
    provider = MockProvider(failing_models={CHEAP_MODEL, EXPENSIVE_MODEL})
    with pytest.raises(ModelUnavailable):
        _run(h, EASY_PROMPT, provider=provider)


# 5) PII fora do atributo ---------------------------------------------------

def test_pii_nunca_em_atributo_so_em_evento_redigido(h):
    email = "joao.silva@example.com"
    cpf = "123.456.789-00"
    prompt = f"Paciente com dengue. Contato: {email}, CPF {cpf}, tel (11) 91234-5678."
    _run(h, prompt)

    spans = h.exporter.get_finished_spans()
    # Nenhuma PII (nem o prompt cru) em qualquer atributo de qualquer span.
    for s in spans:
        for value in dict(s.attributes).values():
            text = str(value)
            assert email not in text
            assert cpf not in text
            assert prompt not in text

    # O conteúdo aparece só em evento, e redigido.
    chat = next(s for s in spans if s.name.startswith("chat "))
    user_events = [e for e in chat.events if e.name == "gen_ai.user.message"]
    assert user_events, "esperava o prompt em evento de span"
    content = user_events[0].attributes["content"]
    assert email not in content and cpf not in content
    assert "[EMAIL]" in content and "[CPF]" in content


# 6) Queima de SLO ----------------------------------------------------------

def test_slo_carrega_do_arquivo_versionado():
    obj = slo_mod.load_objectives(SLO_PATH)
    assert obj.version == 1
    assert {"latency_p95", "availability", "ttft_p95"} <= {s.name for s in obj.slos}


def test_slo_queima_rapida_dispara():
    obj = slo_mod.load_objectives(SLO_PATH)
    target = obj.get("availability").target  # 0.99 -> orçamento de 1%
    alerts = slo_mod.evaluate_burn_alerts(
        obj.error_budget_policy, target,
        {"5m": 0.30, "1h": 0.25, "30m": 0.25, "6h": 0.20},
    )
    fast = next(a for a in alerts if a.short_window == "5m")
    assert fast.firing is True
    assert fast.short_burn >= 14.4


def test_slo_saudavel_nao_dispara():
    obj = slo_mod.load_objectives(SLO_PATH)
    target = obj.get("availability").target
    alerts = slo_mod.evaluate_burn_alerts(
        obj.error_budget_policy, target,
        {"5m": 0.001, "1h": 0.001, "30m": 0.001, "6h": 0.001},
    )
    assert alerts and all(not a.firing for a in alerts)


def test_slo_breach_de_objetivo():
    obj = slo_mod.load_objectives(SLO_PATH)
    lat = obj.get("latency_p95")  # target_ms 3000, maior é pior
    assert slo_mod.evaluate_objective(lat, 3500.0).breached is True
    assert slo_mod.evaluate_objective(lat, 2500.0).breached is False
    avail = obj.get("availability")  # target 0.99, menor é pior
    assert slo_mod.evaluate_objective(avail, 0.95).breached is True
    assert slo_mod.evaluate_objective(avail, 0.999).breached is False


# 7) Dockerfile builda (forma; o build real roda no CI) ---------------------

def test_dockerfile_tem_forma_de_producao():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert text.count("FROM ") >= 2, "esperava multi-stage"
    assert "USER " in text, "esperava usuário não-root"
    assert "HEALTHCHECK" in text


# Endpoints da API ----------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient

    from llmops.app import create_app

    settings = Settings(
        console_traces=False,
        capture_content=True,
        provider="mock",
        environment="test",
        slo_path=str(SLO_PATH),
    )
    return TestClient(create_app(settings))


def test_endpoints_health_answer_metrics_slo(client):
    assert client.get("/healthz").json()["status"] == "ok"
    assert client.get("/readyz").status_code == 200

    r = client.post("/v1/answer", json={"prompt": EASY_PROMPT})
    assert r.status_code == 200
    body = r.json()
    assert body["model"] == CHEAP_MODEL
    assert body["prompt_tokens"] > 0
    assert body["trace_id"]

    metrics_text = client.get("/metrics").text
    assert "llm_requests" in metrics_text

    slo_body = client.get("/slo").json()
    assert slo_body["version"] == 1
