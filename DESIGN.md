# DESIGN — llmops-observability

Documento estilo RFC. Registra as decisões de arquitetura e, principalmente, o
"por que não do outro jeito".

## Contexto

Observabilidade de LLM é diferente de observabilidade de API comum por três
motivos que mudam **o que** se mede: custo e latência correlacionam com tokens
(não com número de requisição); o custo é variável e por chamada; e o
não-determinismo (roteamento, fallback, variação de latência) exige trace por
requisição pra investigar um caso específico.

O princípio que organiza o repo: **OpenTelemetry é o plano de dados; a avaliação
de qualidade é uma camada separada.** Instrumentar e operar (traces, métricas,
SLO, custo) é um problema de infraestrutura, com padrões maduros de SRE. Julgar
se a resposta foi boa é outro problema, offline, com dataset e critério — é o
`agent-eval-kit`. Misturar os dois acopla o serviço online a um julgador e
apaga a fronteira entre "o serviço está confiável" e "as respostas estão boas".
Aqui a qualidade entra como **sinal** (emitível como métrica), não como
julgamento embutido.

## Decisão

1. **OTel com as convenções GenAI.** Atributos `gen_ai.*` padronizados (sistema,
   modelo, tokens, motivo de parada) no span do modelo. Isso faz o telemetry
   funcionar em qualquer backend (Collector, Langfuse, Cloud Trace) sem parser
   custom. Como a semconv GenAI é experimental e se move rápido, a versão está
   **fixada** (`opentelemetry-semantic-conventions==0.65b0`) e há **dupla
   emissão** dos nomes de token (novos e legados) pra sobreviver à transição.
2. **Conteúdo em evento, não em atributo.** Prompt e resposta vão em eventos de
   span, redigidos; nunca em atributo (indexado, com limite, vaza PII). O
   Collector redige/descarta em produção; a redação in-app é defesa em
   profundidade.
3. **Roteamento com fallback.** Modelo barato pro caso fácil, caro pro difícil,
   com queda pra alternativa em erro/timeout. Cada decisão de rota e cada
   fallback vira métrica, pra provar economia e resiliência com número.
4. **SLO com orçamento de erro e taxa de queima em janela dupla.** Não é
   threshold estático: é alvo de confiabilidade em arquivo versionado, com
   alerta multiwindow (padrão SRE do Google).
5. **Mock-first.** O default é um provedor mock determinístico, sem key, no CI e
   na demo. O provedor real entra atrás de flag e de extra. Overhead de
   instrumentação abaixo de 1% — dá pra instrumentar tudo sem culpa.
6. **Deploy conteinerizado.** Dockerfile multi-stage, não-root, health/readiness,
   stateless; notas de Cloud Run com cold start, concorrência e rollback.

## Alternativas consideradas

- **SaaS proprietário de observabilidade de LLM (só ele).** Rápido de começar,
  dashboards prontos. Rejeitado como *única* camada: prende os dados num formato
  fechado, dificulta correlacionar com a observabilidade do resto da stack
  (API, banco) e mistura operação com avaliação. Usamos OTel como plano de dados
  e deixamos o SaaS ser *um* backend possível, não o dono do telemetry.
- **Instrumentar à mão, sem as convenções.** Atributos ad-hoc (`meu_token_count`).
  Funciona no meu dashboard e em nenhum outro. Rejeitado: perde a portabilidade
  que é o ponto inteiro do OTel, e todo backend precisa de parser custom.
- **Conteúdo em atributo de span.** Simples de consultar. Rejeitado: indexado,
  com limite de tamanho e vazando PII no backend — o oposto da disciplina de
  privacidade.
- **Threshold estático de latência pra alerta.** Simples. Rejeitado: alarme
  falso em pico curto e cego pra degradação lenta que queima o orçamento. Taxa
  de queima em janela dupla resolve os dois.

## Tradeoffs

**O que ganhamos:**

- *Portabilidade de backend* — OTel + convenções GenAI rodam em qualquer lugar.
- *Privacidade* — conteúdo em evento redigido, redação no Collector.
- *Custo controlado* — custo é métrica de primeira classe; roteamento com
  economia provada por número; custo por resposta bem-sucedida como sinal de
  FinOps.
- *Confiabilidade* — SLO versionado com taxa de queima, o padrão maduro de SRE.

**Do que abrimos mão:**

- *Conveniência imediata de um SaaS.* Montar tracer/meter/exporter dá mais
  trabalho inicial que ligar um agente proprietário — em troca de não ficar
  preso a um fornecedor.
- *Estabilidade das convenções.* A semconv GenAI ainda muda; pagamos com
  versão fixada e dupla emissão. É custo de manutenção conhecido, não surpresa.
- *Precisão do roteamento.* A heurística de dificuldade erra em casos de borda;
  aceitamos isso na v0 porque o fallback protege e a interface (`choose`) troca
  por um classificador sem mexer no resto.
- *Redação in-app conservadora.* Redigimos "a mais" (falha fechada) e não
  cobrimos nome próprio (exigiria NER). A linha de frente real é o Collector.

O "por que não do outro jeito" acima é a parte que interessa: cada decisão
existe contra uma alternativa mais simples que foi recusada por um motivo de
produção concreto.
