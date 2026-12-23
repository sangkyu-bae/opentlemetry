# CLAUDE.md

Spring Boot 애플리케이션에서 OpenTelemetry(OTel)가 **어떻게 동작하는지 검증**하고, 실무에 적용할 **관측성(Observability) 설계 원칙을 도출**하기 위한 실험용 프로젝트입니다.
운영 서비스가 아니므로 기능 완성도보다 **"이 설정/코드에서 trace·metric·log가 실제로 어떻게 나오는가"를 재현 가능하게 확인하는 것**이 목적입니다.

> 현재 상태: 초기화 단계(문서만 존재). 아래 구조·명령어는 **목표 설계**이며, 코드가 추가되면 실제 내용에 맞게 이 문서를 갱신합니다.

---

## 1. 기술 스택

| 구분 | 선택 |
|---|---|
| Language | Java 21 (LTS, 가상 스레드 실험 포함) |
| Framework | Spring Boot 3.5.x |
| Build | Gradle (Kotlin DSL), 멀티모듈 |
| 계측 | ① OTel Java Agent (zero-code) ② Micrometer Tracing + OTel bridge ③ OTel API 수동 계측 |
| 통신 | HTTP(RestClient), Kafka |
| DB | PostgreSQL + Spring Data JPA |
| 텔레메트리 백엔드 | OTel Collector → Tempo(trace) / Prometheus(metric) / Loki(log) → Grafana |
| 로컬 인프라 | Docker Compose |

---

## 2. 아키텍처

```mermaid
flowchart LR
    client([curl / k6]) -->|HTTP| order[order-service :8081]
    order -->|HTTP RestClient| inventory[inventory-service :8082]
    order -->|JPA| pg[(PostgreSQL)]
    inventory -->|JPA| pg
    order -->|Kafka: order-created| kafka[(Kafka)]
    kafka --> notification[notification-service :8083]
    notification -->|"@Async / @Scheduled / 가상 스레드"| notification

    order & inventory & notification -->|OTLP gRPC 4317 / HTTP 4318| collector[OTel Collector]
    collector --> tempo[Tempo]
    collector --> prom[Prometheus]
    collector --> loki[Loki]
    tempo & prom & loki --> grafana[Grafana :3000]
```

### 모듈 구조 (목표)

```
opentelmetry/
├── CLAUDE.md
├── settings.gradle.kts
├── build.gradle.kts              # 공통 플러그인/버전 관리
├── gradle/libs.versions.toml     # 버전 카탈로그 (OTel, Micrometer 버전은 여기서만 관리)
├── common/                       # 공통 DTO, 수동 계측 유틸(Tracer 래퍼 등)
├── order-service/                # 진입점: HTTP → inventory 호출, DB 저장, Kafka 발행
├── inventory-service/            # 재고 조회/차감 HTTP API, DB
├── notification-service/         # Kafka 소비, @Async/@Scheduled/가상 스레드 경계 실험
├── infra/
│   ├── docker-compose.yml
│   ├── otel-collector/config.yaml
│   ├── tempo/ prometheus/ loki/ grafana/   # 각 백엔드 설정 + Grafana provisioning
│   └── agent/                    # opentelemetry-javaagent.jar 다운로드 위치 (git 제외)
└── docs/
    └── experiments/              # 실험별 결과 기록 (아래 6절 참고)
```

각 서비스 내부는 **단순 레이어드** 구조를 따른다: `controller` / `service` / `repository` / `domain` / `config`.
관측 관련 설정은 `config/observability` 패키지에 모은다.

---

## 3. 계측 모드 (가장 중요한 설계 규칙)

세 가지 방식을 비교하는 것이 이 프로젝트의 핵심이다. **Java Agent와 Micrometer Tracing bridge를 동시에 켜면 HTTP server/client span이 중복 생성되고 두 개의 SDK가 공존**하므로, 실행 단위로 모드를 하나만 선택한다.

| 모드 | 실행 방법 (목표) | Trace 생성 주체 | 비고 |
|---|---|---|---|
| `agent` | `./gradlew :order-service:bootRun -PotelMode=agent` | Java Agent (bytecode 계측) | `micrometer-tracing-bridge-otel` 의존성 제외, `management.tracing.enabled=false` |
| `micrometer` | `./gradlew :order-service:bootRun -PotelMode=micrometer` (기본값) | Spring Boot Observation API | Agent 미부착. Boot가 `OpenTelemetry` SDK 빈을 직접 구성 |
| 수동 계측 | 위 두 모드 위에서 동작 | 개발자 코드 (`Tracer`, `Span`, `Baggage`) | OTel **API**에만 의존. SDK 의존 금지 |

### 수동 계측 규칙
- 비즈니스 코드는 `io.opentelemetry:opentelemetry-api`에만 의존한다. SDK·exporter 클래스를 직접 import하지 않는다.
- `GlobalOpenTelemetry.get()`을 코드 곳곳에서 호출하지 않는다. `OpenTelemetry` 빈을 주입받아 `Tracer`를 만든다.
  - `micrometer` 모드: Spring Boot가 만든 `OpenTelemetry` 빈 사용 (Boot는 Global을 등록하지 않으므로 Global을 쓰면 no-op이 된다).
  - `agent` 모드: `GlobalOpenTelemetry.get()`을 감싸 빈으로 노출하는 설정을 `config/observability`에 두고 프로파일로 분기.
- `Span`을 시작하면 반드시 `try (Scope scope = span.makeCurrent()) { ... } finally { span.end(); }` 형태로 종료한다. 예외는 `span.recordException(e)` + `span.setStatus(StatusCode.ERROR)`.
- Span 이름은 저카디널리티(`inventory.reserve`), 가변 값은 attribute로(`order.id`). 사용자 ID 등 고카디널리티 값을 metric label로 쓰지 않는다.
- 커스텀 attribute 키는 `app.` 접두사를 붙이고, 표준이 있으면 OTel Semantic Conventions를 따른다.

---

## 4. 검증 대상 전파 경로

각 경로에 대해 **세 모드에서 trace가 끊기지 않는지**를 확인하는 것이 실험 단위다.

| 경로 | 확인 포인트 |
|---|---|
| 동기 HTTP | `RestClient`는 반드시 Spring이 주입한 `RestClient.Builder`로 생성해야 계측된다 (`RestClient.create()` 직접 호출 시 micrometer 모드에서 전파 누락). W3C `traceparent` 헤더 확인 |
| Kafka | producer → consumer가 같은 trace로 이어지는지 / 별도 trace + span link인지. micrometer 모드에서는 `spring.kafka.template.observation-enabled=true`, `spring.kafka.listener.observation-enabled=true` 필요 |
| DB (JPA/JDBC) | agent 모드는 JDBC span 자동 생성. micrometer 모드는 기본으로 JDBC span이 없으므로 `datasource-micrometer` 등 추가 필요 여부를 비교 |
| `@Async` | `TaskExecutor`에 `ContextPropagatingTaskDecorator`가 없으면 micrometer 모드에서 context 유실 |
| 가상 스레드 | `spring.threads.virtual.enabled=true` 상태에서 context 전파 여부 |
| `@Scheduled` | 실행마다 새 root trace가 생성되는지 확인 |
| Baggage | `management.tracing.baggage.remote-fields`, MDC 연동(`correlation-fields`)으로 로그에 값이 실리는지 |

로그 상관관계: 모든 서비스 로그 패턴에 `traceId`/`spanId`를 포함한다 (Boot 3.x 기본 `logging.pattern.correlation` 활용).

---

## 5. 개발 명령어 (목표)

```bash
# 인프라 기동 (Collector, Tempo, Prometheus, Loki, Grafana, Kafka, PostgreSQL)
docker compose -f infra/docker-compose.yml up -d

# 빌드 / 테스트
./gradlew build
./gradlew test
./gradlew :order-service:test --tests "*OrderTraceTest"

# 서비스 실행 (모드 선택)
./gradlew :order-service:bootRun -PotelMode=micrometer
./gradlew :order-service:bootRun -PotelMode=agent

# 요청 발생
curl -X POST localhost:8081/orders -H 'Content-Type: application/json' -d '{"productId":1,"quantity":2}'
```

- Grafana: http://localhost:3000 (Explore → Tempo에서 traceId 검색)
- Collector 디버깅: `debug` exporter(verbosity: detailed)를 켜서 Collector 로그로 수신 데이터를 확인한다.
- Windows 환경이므로 Gradle wrapper는 PowerShell에서 `.\gradlew.bat`으로 실행해도 된다.

### 공통 설정 기준 (micrometer 모드)
```yaml
management:
  tracing:
    sampling:
      probability: 1.0          # 실험용: 전량 샘플링
  otlp:
    tracing:
      endpoint: http://localhost:4318/v1/traces
    metrics:
      export:
        url: http://localhost:4318/v1/metrics
```
agent 모드는 `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_TRACES_SAMPLER` 등 **환경 변수**로 설정하고, 설정은 `bootRun` 태스크에서 주입한다.

---

## 6. 실험 기록 규칙

이 프로젝트의 산출물은 코드보다 **검증된 결론**이다.

- 실험 1건 = `docs/experiments/NNN-주제.md` 1개 (예: `003-kafka-context-propagation.md`)
- 형식: **가설 → 설정(모드/의존성/프로퍼티) → 재현 절차 → 결과(Grafana 캡처 또는 span 트리) → 결론/설계 원칙**
- 결과가 예상과 다르면 그 원인(어떤 auto-configuration, 어떤 instrumentation이 동작/미동작했는지)까지 적는다.
- 추측으로 결론을 쓰지 않는다. 실제 실행으로 확인되지 않은 내용은 "미검증"으로 표시한다.

---

## 7. 테스트 규칙

- 계측 검증 테스트는 `opentelemetry-sdk-testing`의 `InMemorySpanExporter` / `OpenTelemetryExtension`으로 span을 수집해 **span 이름, parent-child 관계, attribute**를 assert한다.
- 통합 테스트(Kafka, PostgreSQL)는 Testcontainers를 사용한다.
- "trace가 이어진다"는 같은 `traceId` + 올바른 `parentSpanId`로 검증한다. 로그 출력만으로 판단하지 않는다.

---

## 8. 의존성·버전 관리

- 모든 버전은 `gradle/libs.versions.toml`에서만 관리한다.
- Micrometer / OTel SDK 버전은 Spring Boot BOM이 관리하는 버전을 우선 사용하고, 임의로 override하지 않는다. override가 필요하면 이유를 주석으로 남긴다.
- OTel Java Agent jar는 저장소에 커밋하지 않는다 (`infra/agent/`에 Gradle 태스크로 다운로드, 버전은 카탈로그에서 관리).
- `opentelemetry-spring-boot-starter`는 이번 비교 대상에서 제외한다. 추가하면 micrometer bridge와 SDK가 중복 구성되므로 도입 시 별도 실험으로 다룬다.

---

## 9. Git 규칙

- 원격 저장소: https://github.com/sangkyu-bae/opentlemetry.git (기본 브랜치 `main`)
- `main`에 직접 push하지 않는다. `feature/<주제>` 브랜치 → PR → merge.
  - 예: `feature/kafka-propagation`, `feature/agent-mode`, `docs/exp-003-async`
- 커밋 메시지는 Conventional Commits, 본문은 한국어 허용.
  - `feat:` 기능/계측 코드, `fix:` 버그, `docs:` 문서·실험 기록, `chore:` 빌드·인프라 설정, `test:` 테스트, `refactor:` 리팩터링
  - 예: `feat(order): RestClient 호출에 수동 span 추가`
- 커밋 금지: `.env`, agent jar, IDE 설정, 로컬 실행 산출물.

---

## 10. Claude 작업 가이드

- 설정 변경 시 **어떤 모드(agent/micrometer)에 영향을 주는지** 먼저 명시한다.
- 동작을 설명할 때는 근거가 되는 클래스(예: `OpenTelemetryTracingAutoConfiguration`, `ObservationRegistry`)나 공식 문서를 함께 제시한다.
- Spring Boot 3.5 / OTel 최신 버전에서 프로퍼티명이 바뀐 경우가 많으므로, 기억에 의존하지 말고 문서·소스로 확인 후 적용한다.
- 새 실험을 시작하면 `docs/experiments/`에 문서를 먼저 만들고 코드 작업을 진행한다.
