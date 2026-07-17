# llmops-observability

Um serviço de LLM pequeno, instrumentado ponta a ponta: cada requisição vira um
trace (recuperação, roteamento, chamada de modelo), com os sinais próprios de
LLM em cima (tokens, custo, TTFT, cache, decisão de rota), SLOs com alerta por
taxa de queima, tudo em OpenTelemetry e empacotado num container pronto pra
Cloud Run. Roda **mock-first**: um comando, sem API key.

> Domínio de saúde sintético. É o par _online_ do
> [`agent-eval-kit`](#9-decisões-de-design-e-o-agent-eval-kit): este repo
> **instrumenta e opera**; quem julga se a resposta foi boa é a camada de
> avaliação.

---

## 2. O problema: LLM em produção é infraestrutura

Monitorar um serviço de LLM não é monitorar uma API comum. Três diferenças
mudam o que você mede:

- **Token, não requisição.** Latência e custo correlacionam com a contagem de
  tokens, não com o número de chamadas. Medir só req/s esconde o que importa.
- **Custo é variável e por chamada.** Cada resposta tem um preço diferente.
  Custo vira métrica de primeira classe, não relatório mensal manual.
- **Não-determinismo.** A mesma pergunta pode ir pro modelo barato ou pro caro,
  cair num fallback, variar em latência. Você precisa do trace pra entender uma
  requisição específica.

A tese do repo: trate LLM como infraestrutura de primeira classe. Os mesmos
padrões de confiabilidade que você aplica a API e banco — SLO, alerta,
atribuição de custo, trace de incidente — valem pra cada chamada de modelo.

---

## 3. O trace de uma requisição

```mermaid
sequenceDiagram
  participant C as Cliente
  participant S as Serviço /v1/answer
  participant R as Roteador
  participant M as Modelo (mock/real)
  C->>S: prompt
  Note over S: span llm.request (raiz do trace)
  S->>S: retrieve_context (span)
  S->>R: route (span) — fácil→barato / difícil→caro
  R-->>S: id do modelo
  S->>M: chat {model} (span, atributos gen_ai.*)
  Note over M: erro/timeout → fallback pro outro modelo (métrica)
  M-->>S: texto + tokens + custo + TTFT
  S->>S: guardrail (span)
  S-->>C: resposta + metadados (trace_id, modelo, custo…)
```

O conteúdo (prompt e resposta) **não** vai em atributo de span: vai em evento
(`gen_ai.user.message`, `gen_ai.choice`), redigido. Ver [privacidade](#6-privacidade).

---

## 4. Como rodar (mock, um comando)

Requer Python ≥ 3.11.

```bash
pip install .        # instala o pacote e as dependências (OTel, FastAPI, …)
python -m llmops     # sobe o serviço em http://localhost:8080
```

Faça uma pergunta:

```bash
curl -s -X POST http://localhost:8080/v1/answer \
  -H 'Content-Type: application/json' \
  -d '{"prompt":"O que e febre?"}'
```

A resposta traz os metadados operacionais: `model`, `tier`, `difficulty`,
`prompt_tokens`, `completion_tokens`, `cost_usd`, `ttft_ms`, `total_ms`,
`used_fallback`, `trace_id`.

### Ver os traces e as métricas localmente

- **Traces:** com `LLMOPS_CONSOLE_TRACES=true` (default), cada span sai no
  console em JSON — dá pra ver os atributos `gen_ai.*` e os eventos de conteúdo.
- **Métricas:** `GET /metrics` expõe tudo no formato Prometheus, sem backend
  externo:

```bash
curl -s http://localhost:8080/metrics | grep '^llm_'
```

- **SLOs:** `GET /slo` devolve os objetivos carregados do arquivo versionado.
- **Backend real (opcional):** aponte `LLMOPS_OTLP_ENDPOINT` pra um Collector
  ou Langfuse e traces + métricas saem por OTLP.

### Rodar os testes

```bash
pip install .[dev] && pytest -q
```

Todos os testes usam o `MockProvider` e exportadores em memória — sem rede, sem
key. Endpoints: `/v1/answer`, `/healthz`, `/readyz`, `/metrics`, `/slo`.

---

## 5. Os sinais específicos de LLM

Além do RED de serviço (taxa, erro, duração), o app mede:

| Sinal | Métrica | Por que importa |
|---|---|---|
| Tokens de entrada/saída | `llm.tokens.input` / `llm.tokens.output` | É o que dirige custo e latência. |
| Custo por requisição | `llm.cost` (US$) | FinOps por chamada, agregável por modelo. |
| **TTFT** | `llm.ttft` | **Primeiro sinal de enfileiramento sob carga** — a contagem de tokens não revela isso. Sobe antes da duração total. |
| Latência total | `llm.request.duration` | p50/p95/p99. |
| Decisão de rota | `llm.route.decisions` | Prova a economia do roteamento com número. |
| Fallback | `llm.fallbacks` | Resiliência: quantas quedas e por quê. |
| Taxa de cache | `llm.cache.lookups` | Sempre _miss_ na v0 (cache é [futuro](#10-futuro)). |

Dois destaques:

- **TTFT** é o sinal que separa "está lento" de "está enfileirando". Sob carga,
  o TTFT sobe antes da duração total; é o gatilho pra ajustar concorrência.
- **Custo por resposta bem-sucedida** (`rate(custo) / rate(requests ok)`) é o
  número de FinOps que importa: custo dividido só pelo que deu certo, não pelo
  total. Está no dashboard.

O dashboard em [`dashboards/llm.json`](dashboards/llm.json) (Grafana) tem todos
esses painéis.

---

## 6. Privacidade

Guardar prompt e resposta em **atributo** de span é anti-padrão: atributo é
indexado, tem limite de tamanho e vaza PII no backend. Duas camadas:

1. **Conteúdo em evento, nunca em atributo.** O prompt e a resposta vão em
   eventos de span (`gen_ai.user.message`, `gen_ai.choice`), já redigidos
   in-app ([`redaction.py`](llmops/redaction.py) cobre e-mail, CPF, CNPJ,
   telefone, cartão SUS e cartão de crédito). O log estruturado passa pelo mesmo
   filtro de redação.
2. **Redação no Collector.** Em produção, o Collector redige ou descarta o
   evento de conteúdo sem tocar no app — é a linha de frente, o in-app é defesa
   em profundidade.

Há um teste dedicado (`test_pii_nunca_em_atributo_so_em_evento_redigido`) que
prova: nenhuma PII em atributo de span, conteúdo só em evento e redigido.

---

## 7. SLOs e alerta por taxa de queima

Os SLOs moram em [`slo/objectives.yaml`](slo/objectives.yaml) (versionado, não
hardcoded): latência p95 < 3s, disponibilidade 99%, TTFT p95 < 800ms, janela de
30 dias. A política de orçamento de erro usa **alerta por taxa de queima em
janela dupla** (padrão SRE):

- **Queima rápida:** janelas 5m + 1h, limiar 14.4× (gasta 2% do orçamento de
  30d em 1h). Página na hora.
- **Queima lenta:** janelas 30m + 6h, limiar 6× (gasta 5% em 6h). Ticket.

O alerta só dispara quando **as duas janelas** passam do limiar: a longa evita
alarme falso de pico curto, a curta garante reação rápida a incidente real. A
lógica está em [`slo.py`](llmops/slo.py), provada por teste
(`test_slo_queima_rapida_dispara`). Em produção, as regras de gravação rodam no
Prometheus/Cloud Monitoring.

---

## 8. Deploy no Cloud Run

`Dockerfile` multi-stage, imagem enxuta, usuário não-root, `HEALTHCHECK`. App
stateless, config por env, segredo no Secret Manager. As notas completas —
`min-instances` e CPU boost pra cold start, concorrência guiada por TTFT,
rollback por revisão — estão em [`deploy/cloud-run.md`](deploy/cloud-run.md).

---

## 9. Decisões de design e o agent-eval-kit

O princípio que atravessa tudo: **OpenTelemetry é o plano de dados, e a
avaliação de qualidade é uma camada separada.** Este repo instrumenta e opera;
quem julga se a resposta foi boa é o **`agent-eval-kit`** (avaliação offline).
Aqui a qualidade entra como **sinal** (pode ser emitida como métrica), não como
julgamento — o serviço online consome o sinal, não reinventa a avaliação.

As decisões, alternativas e tradeoffs (por que OTel e não um SaaS proprietário,
por que conteúdo em evento, o que abrimos mão) estão em
[`DESIGN.md`](DESIGN.md).

---

## 10. Futuro

Fora de escopo por enquanto, de propósito:

- **Cache semântico.** A taxa de cache já é medida; o cache em si é o próximo
  passo (dedupe de perguntas parecidas antes de chamar o modelo).
- **Teste de carga.** Vizinho, não implementado. O TTFT é o sinal que amarraria
  com isso.
- **Mais provedores.** O `RealProvider` traz Anthropic atrás de flag; Vertex e
  OpenAI seguem a mesma interface.
- **Classificador de dificuldade.** Hoje a rota é heurística (tamanho +
  marcadores); pode virar um classificador pequeno sem mexer no resto.
