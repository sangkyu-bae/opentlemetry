# 006. 보안 이벤트의 전수 보존과 trace 연결

- 상태: **설계 초안. 코드 없음, 실행 안 함.** 아래 가설과 예상은 모두 미검증이다.
- 작성일: 2026-12-25
- 환경(예정): Spring Boot 3.5.16 / OTel Java Agent 2.34.0 / Collector contrib 0.167.0
- 상위 계획: [`SECURITY-OBSERVABILITY.md`](../SECURITY-OBSERVABILITY.md)

## 배경

지금까지의 실험은 trace를 100% 샘플링했다. 운영에서는 비용 때문에 비율을 낮춘다. Spring Boot의 기본값도 10%다.
성능 분석이라면 10%로도 충분하지만, "누가 남의 주문을 조회하려 했는가"는 한 건도 빠지면 안 된다.

확인할 것은 두 가지다.
1. trace 샘플링을 낮춰도 보안 이벤트는 **한 건도 빠지지 않는가**
2. 업무 코드를 바꾸지 않고 micrometer, agent 두 모드에서 **같은 필드**가 나오는가

## 구조

```mermaid
flowchart LR
    client([요청 200건]) --> order["order-service<br/>GET /orders/{id}"]
    order -->|"span (10% 샘플링)"| tp[traces 파이프라인]
    order -->|"보안 이벤트 (SLF4J)"| choice{경로}
    choice -->|"P1: OTLP"| lp[logs 파이프라인]
    choice -->|"P2: JSON 파일 → file_log"| lp
    tp --> traces[(traces.jsonl / Tempo)]
    lp --> logs[(logs.jsonl / Loki)]
    traces -.->|traceId로 대조| logs
```

## 시나리오

주문에 소유자를 두고, 요청 헤더의 사용자와 비교한다. 실제 인증은 구현하지 않는다.

| 요청 | 응답 | 보안 이벤트 |
|---|---|---|
| 본인 주문 조회 100건 | 200 | `outcome=success` |
| 타인 주문 조회 100건 | 403 | `outcome=failure`, `reason=not_owner` |

업무 코드가 남기는 이벤트 초안:
```java
securityLog.atInfo()
        .addKeyValue("event.action", "order.read")
        .addKeyValue("event.outcome", "failure")
        .addKeyValue("app.security.event_id", eventId)      // 유실, 중복을 세는 기준
        .addKeyValue("app.security.reason", "not_owner")
        .addKeyValue("app.order.id", orderId)
        .log("order access denied");
```
- 이름이 정해진 로거(`security`) 하나로만 남긴다. 그래야 Collector나 Logback에서 따로 분기할 수 있다.
- `event.action`, `event.outcome`은 ECS의 필드 이름이다. OTel Semantic Conventions를 따를지는 아직 정하지 않았다.
- 사용자 ID는 원문을 남기지 않는다. 가명 처리 방법은 구현할 때 정한다.

## 비교 구성

| 구성 | 모드 | 이벤트 경로 | trace 샘플링 |
|---|---|---|---|
| A-100 | agent | P1 OTLP | 앱 100% (기준) |
| A-10 | agent | P1 OTLP | 앱 10% |
| M-100 | micrometer | P1 OTLP | 앱 100% (기준) |
| M-10 | micrometer | P1 OTLP | 앱 10% |
| A-file | agent | P2 파일 | 앱 10% |
| M-file | micrometer | P2 파일 | 앱 10% |
| A-tail | agent | P1 OTLP | 앱 100%, Collector에서 10% + 403은 전부 보존 |
| M-tail | micrometer | P1 OTLP | 위와 같음 |

### 모드별 설정

| 항목 | micrometer 모드 | agent 모드 |
|---|---|---|
| 샘플링 10% | `management.tracing.sampling.probability=0.1` | `otel.traces.sampler=parentbased_traceidratio`, `otel.traces.sampler.arg=0.1` |
| P1 OTLP | `management.otlp.logging.endpoint` 지정 + **OpenTelemetry Logback appender를 직접 추가**하고 `OpenTelemetryAppender.install(...)` 호출. Boot에는 appender가 들어 있지 않다 | 기본으로 전송됨. key/value는 기본으로 수집된다고 문서에 나와 있다 (아래 참고) |
| P2 파일 | `logging.structured.format.file=ecs` | 같음 |

- Agent의 key/value 수집은 `otel.instrumentation.common.logging.structured-attributes.included` / `.excluded`로 조절한다. 2.34.0 jar에 이 이름이 있는 것은 확인했다. 예전 이름인 `…logback-appender.experimental.capture-key-value-pair-attributes`도 함께 들어 있어서, **설정 없이 수집되는지는 실행해서 확인해야 한다.**
- micrometer P1의 appender는 Boot BOM이 관리하지 않는 의존성일 수 있다. Boot가 쓰는 OTel SDK 버전과 맞는 버전을 먼저 확인한다.

## 가설

| # | 가설 |
|---|---|
| E1 | 앱 샘플링을 10%로 낮춰도 보안 이벤트는 두 모드 모두 200건이 남는다. OTel 로그 SDK는 기본으로 샘플링 여부를 보고 로그를 버리지 않는다(`trace_based` 기본값 `false`) |
| E2 | 대신 **연결이 끊긴다.** 샘플링에서 빠진 요청의 이벤트에도 traceId는 있지만, 그 trace는 저장소에 없다. 200건 중 약 180건이 여기에 해당한다 |
| E3 | P1에서는 업무 필드(`event.*`, `app.*`)의 이름과 값이 두 모드에서 같다. resource 속성은 다르다 |
| E4 | P2에서는 trace 필드의 이름이 모드마다 다르다. micrometer는 MDC에 `traceId`, agent는 `trace_id`를 넣기 때문이다. 이름을 맞추는 처리가 필요하다 |
| E5 | 앱은 100% 보내고 Collector `tail_sampling`에서 403 trace를 모두 남기면, 거부 이벤트 100건은 trace와 모두 연결된다. 단, 응답 코드를 담는 span 속성 이름이 모드마다 달라서 조건을 두 개 써야 한다 |

## 판정 기준

| 확인 | 방법 | 통과 |
|---|---|---|
| 유실 | `logs.jsonl`의 고유 `app.security.event_id` 수 | 200 |
| 중복 | 전체 이벤트 수 - 고유 ID 수 | 0 |
| 샘플링이 실제로 적용됐는가 | `traces.jsonl`의 `GET /orders/{id}` trace 수 | 10% 구성에서 7~33 (기댓값 20, ±3σ) |
| traceId가 맞는가 | 100% 구성에서 이벤트의 traceId와 해당 SERVER span의 traceId 비교 | 200건 모두 같음 |
| trace 연결 | 이벤트의 traceId가 `traces.jsonl`에 있는 비율 | 100% 구성은 200/200, `-tail` 구성은 거부 이벤트 100/100. 10% 구성은 통과 기준 없이 비율만 기록 |
| 필드 일치 | 두 모드의 이벤트 필드 이름과 타입 비교 | E3, E4대로 나오는지 기록 |
| 민감정보 | 이벤트에 사용자 ID 원문이 있는지 검색 | 0건 |

샘플링 확인을 따로 두는 이유는, 설정이 먹지 않아서 100%가 남은 것을 "이벤트가 다 남았다"로 잘못 읽지 않기 위해서다.

## 필요한 변경 (구현할 때)

| 위치 | 변경 | 영향받는 모드 |
|---|---|---|
| `order-service` | `PurchaseOrder`에 소유자 필드, `GET /orders/{id}`, 보안 이벤트 로깅 | 둘 다 |
| `build.gradle.kts`, `libs.versions.toml` | OpenTelemetry Logback appender | micrometer만 |
| `infra/otel-collector/` | 실험용 설정 파일 추가 (`file_log`, `tail_sampling`). 기본 `config.yaml`은 그대로 둔다 | 둘 다 |
| `scripts/experiment.py` | 200건 요청 시나리오, 이벤트 집계, 모드 정의 | 둘 다 |

- `POST /orders`에 소유자가 추가되면 실험 001~005의 요청 형식이 깨질 수 있다. 소유자는 선택 값으로 둔다.
- 새 동작은 프로퍼티로 켤 때만 적용해서 기존 실험 결과에 영향을 주지 않게 한다.

## 재현 절차

구현 후 작성.

## 결과

실행 후 작성.

## 결론 / 설계 원칙

실행 후 작성.

## 참고

- [Spring Boot 3.5: Loggers (OpenTelemetry)](https://docs.spring.io/spring-boot/3.5/reference/actuator/loggers.html)
- [Spring Boot 3.5: Structured Logging](https://docs.spring.io/spring-boot/3.5/reference/features/logging.html)
- [Spring Boot 3.5: Tracing](https://docs.spring.io/spring-boot/3.5/reference/actuator/tracing.html)
- [OTel Java Agent: Logback appender](https://github.com/open-telemetry/opentelemetry-java-instrumentation/blob/main/instrumentation/logback/logback-appender-1.0/javaagent/README.md)
- [OTel Logs SDK 명세 (`trace_based`)](https://opentelemetry.io/docs/specs/otel/logs/sdk/)
- [OTel Java 설정 (sampler)](https://opentelemetry.io/docs/languages/java/configuration/)
