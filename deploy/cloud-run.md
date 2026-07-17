# Deploy no Cloud Run

Notas de operação para subir o `llmops-observability` no Cloud Run. O app é
stateless e escala horizontal sem dor: toda config vem de variável de ambiente,
o segredo vem do Secret Manager e a telemetria sai por OTLP.

## 1. Build e push da imagem

```bash
PROJECT=seu-projeto
REGION=us-central1
IMAGE=$REGION-docker.pkg.dev/$PROJECT/llmops/llmops-observability:$(git rev-parse --short HEAD)

gcloud builds submit --tag "$IMAGE" .
```

O `Dockerfile` é multi-stage, roda como usuário não-root (`appuser`, uid 10001)
e traz `HEALTHCHECK`. A porta é lida de `LLMOPS_PORT` (o Cloud Run injeta `PORT`;
mapeie `LLMOPS_PORT=$PORT` no deploy ou fixe 8080).

## 2. Segredo no Secret Manager (nunca no código)

A API key do provedor real jamais vai em variável de ambiente commitada nem no
schema. Fica no Secret Manager e é montada como env na revisão:

```bash
echo -n "$SUA_API_KEY" | gcloud secrets create llmops-api-key --data-file=-
# conceda acesso à service account de runtime
gcloud secrets add-iam-policy-binding llmops-api-key \
  --member="serviceAccount:$RUNTIME_SA" --role="roles/secretmanager.secretAccessor"
```

## 3. Deploy

```bash
gcloud run deploy llmops-observability \
  --image "$IMAGE" \
  --region "$REGION" \
  --allow-unauthenticated \
  --port 8080 \
  --set-env-vars "LLMOPS_PORT=8080,LLMOPS_PROVIDER=mock,LLMOPS_ENVIRONMENT=prod,LLMOPS_CONSOLE_TRACES=false" \
  --set-env-vars "LLMOPS_OTLP_ENDPOINT=https://seu-collector:4318" \
  --set-secrets "LLMOPS_API_KEY=llmops-api-key:latest" \
  --min-instances 1 \
  --cpu-boost \
  --concurrency 40 \
  --cpu 1 --memory 512Mi
```

Para valer com o provedor real, troque `LLMOPS_PROVIDER=real` e garanta que a
imagem tenha o extra instalado (adicione `.[real]` no `pip install` do
Dockerfile, ou uma imagem separada). O default é `mock`, que sobe sem key.

## 4. Cold start: min-instances e CPU boost

Modelo grande e SDK pesado fazem o primeiro request de uma instância fria doer.
Dois ajustes, os mesmos que a gente usa em produção:

- `--min-instances 1`: mantém uma instância quente, elimina o cold start do
  caminho crítico do primeiro usuário. Suba conforme o tráfego de base.
- `--cpu-boost`: dá CPU extra durante a inicialização, encurta o tempo de
  primeiro request quando uma instância nova precisa subir sob pico.

## 5. Health e readiness

- `GET /healthz` — liveness. Barato, não toca no provedor. É o que o
  `HEALTHCHECK` do container e o probe de liveness usam.
- `GET /readyz` — readiness. Com `provider=real`, só fica pronto quando a API
  key está presente; assim o Cloud Run não manda tráfego pra uma revisão que
  não consegue chamar o modelo.

## 6. Concorrência

`--concurrency` define quantas requisições simultâneas cada instância aceita.
LLM é I/O-bound (espera o modelo), então dá pra ir além de 1. Comece em ~40 e
ajuste olhando o TTFT: quando o TTFT começa a subir sob carga, é sinal de
enfileiramento — baixe a concorrência ou suba instâncias. Esse é o valor do
TTFT como sinal.

## 7. Rollback por revisão

Cada deploy é uma revisão imutável. Rollback é redirecionar o tráfego:

```bash
gcloud run revisions list --service llmops-observability --region "$REGION"
gcloud run services update-traffic llmops-observability \
  --region "$REGION" --to-revisions REVISAO_ANTERIOR=100
```

Para canário, divida o tráfego (`--to-revisions NOVA=10,ANTIGA=90`) e observe o
dashboard e o alerta de queima antes de promover a 100%.

## 8. Telemetria em produção

Com `LLMOPS_OTLP_ENDPOINT` apontando pro Collector, traces e métricas saem por
OTLP. O Collector é onde a redação de conteúdo de verdade acontece (redigir ou
descartar o evento de conteúdo), sem tocar no app. O `/metrics` (Prometheus)
continua disponível para scrape local ou sidecar. A avaliação de qualidade é
camada separada — ver o cross-link pro `agent-eval-kit` no README.
