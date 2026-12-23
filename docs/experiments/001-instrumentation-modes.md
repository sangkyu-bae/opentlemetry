# 001. 계측 모드별 trace 구조 비교 (HTTP + JPA)

- 실행일: 2026-12-23
- 환경: Spring Boot 3.5.16 / Java 21.0.13 (Temurin) / Micrometer Tracing 1.5.12 / OTel API·SDK 1.49.0 / OTel Java Agent 2.34.0 / Collector contrib 0.167.0
- 재현: `docker compose -f infra/docker-compose.yml up -d` → 모드별 `bootJar` 빌드 → `python scripts/experiment.py micrometer agent both micrometer-jdbc`
- 원본 출력: `build/experiments/<mode>.json` (git 제외)

## 가설 (CLAUDE.md 초안의 미검증 항목)

| # | 가설 |
|---|---|
| H1 | micrometer 모드에서 `RestClient.create()`로 만든 클라이언트는 trace 를 전파하지 않는다 |
| H2 | micrometer 모드는 기본으로 JDBC span 이 없다 (`datasource-micrometer` 필요) |
| H3 | micrometer 모드에서 Boot 는 `GlobalOpenTelemetry` 를 등록하지 않으므로 Global 은 no-op 이다 |
| H4 | agent 모드에서 Boot 가 자체 SDK 빈을 만들어 충돌할 수 있다 |
| H5 | Agent + Micrometer bridge 동시 사용 시 span 이 중복된다 |
| H6 | OTel API 로 만든 수동 span 은 두 모드 모두에서 하위 HTTP client span 의 부모가 된다 |

## 시나리오

`POST /orders` 1건 → order-service 가 inventory-service `POST /inventory/{id}/reserve` 호출 → 양쪽 JPA 쿼리.
호출부는 수동 계측 `inventory.reserve` 로 감싼다.

- `client=builder|raw` : 주입받은 `RestClient.Builder` vs `RestClient.create()`
- `manual=otel|observation` : OTel API `Span.makeCurrent()` vs Micrometer `Observation.observe()`

## 결과

### micrometer (Agent 없음, bridge-otel + exporter-otlp)

```
# client=builder & manual=otel
order SERVER http post /orders
  ├─ order INTERNAL inventory.reserve          ← 수동 span (자식 없음!)
  └─ order CLIENT   http post                  ← 수동 span 의 형제
       └─ inventory SERVER http post /inventory/{productId}/reserve

# client=raw & manual=otel  → trace 2개로 분리
order SERVER http post /orders
  └─ order INTERNAL inventory.reserve
inventory SERVER http post /inventory/{productId}/reserve   (별도 root)

# client=builder & manual=observation
order SERVER http post /orders
  └─ order INTERNAL inventory.reserve
       └─ order CLIENT http post
            └─ inventory SERVER ...
```
- DB span: 0개 (양 서비스)
- `/debug/otel`: `OpenTelemetry` 빈 = `OpenTelemetrySdk`, Global = no-op (`globalTracerProducesValidSpan=false`), `beanIsGlobal=false`
- 콘솔 로그: Boot 기본 correlation 패턴으로 `[traceId-spanId]` 출력됨. OTLP 로그 export 없음.

### micrometer-jdbc (+ datasource-micrometer-spring-boot 1.5.1)
- JDBC span 생성됨: `connection`, `query`, `result-set`, `generated-keys` (이름이 일반적이라 어떤 쿼리인지 span 이름만으로는 구분 불가)
- 나머지 구조는 micrometer 와 동일
- 참고: 이 실행 당시 하네스의 `db_spans` 집계는 datasource-micrometer span(`jdbc.datasource.*` 속성)을 세지 못해 0으로 나왔다. 판정은 span 트리로 했고, 집계 로직은 2026-12-23에 수정했다

### agent (Agent 만, bridge/SDK 의존성 제외)

```
order SERVER POST /orders                          (tomcat-10.0)
  ├─ order INTERNAL PurchaseOrderRepository.save   (spring-data)
  │    ├─ order CLIENT INSERT otel.purchase_order  (jdbc)
  │    └─ ... Session.persist / Transaction.commit (hibernate)
  └─ order INTERNAL inventory.reserve              ← 수동 span (OTel API)
       └─ order CLIENT POST                        (java-http-client)
            └─ inventory SERVER POST /inventory/{productId}/reserve
                 ├─ inventory CLIENT SELECT otel.product
                 └─ inventory CLIENT UPDATE otel.product
```
- `client=raw` 도 동일하게 한 trace 로 이어짐 (Agent 는 JDK HttpClient 자체를 계측)
- `manual=observation` 은 span 을 만들지 않음 (Observation 에 tracing handler 가 없음)
- `/debug/otel`: `OpenTelemetry` 빈 = Global = `ApplicationOpenTelemetry127` (Agent bridge), Boot SDK 빈 없음, `micrometerTracerBeans` 없음
- 콘솔 로그: **traceId 없음** (Boot correlation 패턴은 Micrometer Tracing 이 있을 때만 채워짐). 대신 Agent 가 로그를 OTLP 로 export 하며 각 record 에 traceId 포함 → Loki 에서 trace 연결 가능

### both (Agent + bridge 동시, 잘못된 구성)

```
order SERVER POST /orders                      <agent>
  ├─ order SERVER  http post /orders           <boot-sdk>   ← SERVER span 중복
  ├─ order CLIENT  http post                   <boot-sdk>   ← CLIENT span 중복
  ├─ order INTERNAL inventory.reserve          <boot-sdk>
  ├─ order INTERNAL PurchaseOrderRepository.save ...  <agent>
  └─ order CLIENT  POST                        <agent>
       ├─ inventory SERVER POST ...            <agent>
       └─ inventory SERVER http post ...       <boot-sdk>   ← 같은 부모 아래 SERVER 2개
(별도 root) order/inventory CLIENT POST http://localhost:4318/v1/metrics  <agent>  ← 10초마다
```
- 두 SDK 의 span 이 **같은 trace 에 섞여** 나온다. Agent 가 앱의 OTel Context 를 브리징하므로 Boot SDK span 의 부모가 Agent span 이 된다.
- resource 가 서로 다르다 (Agent: `host.*`, `process.*` 포함 / Boot SDK: `service.name`, `telemetry.sdk.*` 만) → 같은 서비스가 Tempo 에서 두 종류 resource 로 보임
- `inventory-service` 의 Boot SERVER span 부모는 Agent 의 `java-http-client` CLIENT span → `traceparent` 헤더는 더 안쪽(JDK HttpClient)에서 주입한 Agent 값이 최종 적용됨
- Agent 가 Micrometer OTLP metrics registry 의 `HttpURLConnection` export 요청까지 계측 → 고아 trace 가 주기적으로 생성됨
- `/debug/otel`: 빈 = Boot `OpenTelemetrySdk`, Global = Agent → `beanIsGlobal=false` (SDK 2개 공존)

## 가설 판정

| # | 판정 | 근거 |
|---|---|---|
| H1 | ✅ 맞음 (micrometer 한정) | raw 시나리오에서 trace 2개로 분리. agent 모드에서는 raw 도 전파됨 |
| H2 | ✅ 맞음 | micrometer: DB span 0개, micrometer-jdbc: 생성 |
| H3 | ✅ 맞음 | `globalTracerProducesValidSpan=false`. 단 **측정 함정**: no-op Tracer 는 부모 SpanContext 를 그대로 감싸 반환하므로 `setNoParent()` 없이 요청 처리 중에 측정하면 valid 로 나온다 (첫 측정에서 실제로 오판함) |
| H4 | ❌ 틀림 (현재 구성 기준) | agent 모드에서는 SDK 가 classpath 에 없어 Boot `OpenTelemetryAutoConfiguration` 이 동작하지 않음. 충돌은 bridge/exporter 를 남겨둔 경우(both)에만 발생 |
| H5 | ✅ 맞음 + 추가 부작용 | SERVER/CLIENT 중복, resource 이원화, metric export 요청의 고아 trace |
| H6 | ❌ 틀림 (micrometer 모드) | micrometer 모드에서 OTel API span 은 Observation 기반 client span 의 부모가 되지 못함(형제). Observation 의 부모는 `ObservationRegistry` 의 current observation 으로 결정되기 때문 (추정, 소스 확인 필요). agent 모드에서는 OTel API span 이 정상적으로 부모가 됨 |

## 결론 / 설계 원칙

1. **모드는 서비스(배포) 단위로 하나만**: Agent 와 bridge 를 같이 두면 중복 span 이상의 문제가 생긴다(SDK 2개, resource 이원화, 노이즈 trace). Agent 를 쓰는 배포 산출물에서는 `micrometer-tracing-bridge-otel`, `opentelemetry-exporter-otlp`, `micrometer-registry-otlp` 를 빌드 단계에서 제외한다.
2. **수동 계측 API 는 모드에 맞춘다** — "OTel API 하나로 통일"은 성립하지 않는다.
   - micrometer 모드: 하위에 계측된 호출(HTTP/JDBC/Kafka)을 감싸는 span 은 `Observation` API 로 만든다. OTel API span 은 leaf 작업에만 쓴다.
   - agent 모드: OTel API (`Tracer` 빈) 사용. Observation 은 metric 용으로만 동작.
3. **HTTP 클라이언트는 반드시 주입받은 `RestClient.Builder` 로 생성** (micrometer 모드에서 `RestClient.create()` 는 전파 단절).
4. **DB 가시성**: Agent 는 spring-data → hibernate → jdbc 계층까지 의미 있는 이름(`SELECT otel.product`)으로 제공. micrometer 모드는 `datasource-micrometer` 를 추가해도 span 이름이 일반적(`query`)이므로 상세는 attribute 로 확인해야 한다.
5. **로그 상관관계 경로가 모드마다 다르다**: micrometer 는 콘솔 MDC(`traceId`), agent 는 OTLP 로그 레코드의 traceId. agent 모드에서 콘솔에도 찍으려면 Agent MDC 키(`trace_id`, `span_id`)를 패턴에 추가해야 한다 (미검증).

## 미검증 / 다음 실험 후보
- H6 의 원인을 Micrometer 소스(`ObservationRegistry` current observation 결정 로직)로 확인
- agent 모드 콘솔 로그 패턴에 `%X{trace_id}` 추가 시 출력 여부
- `/actuator/health` 호출이 trace 로 남는 노이즈 제거 (micrometer: `ObservationPredicate`, agent: 샘플러/규칙)
- Kafka / `@Async` / 가상 스레드 / `@Scheduled` 전파 (notification-service 추가 후)
