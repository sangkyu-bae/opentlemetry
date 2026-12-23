# 004. @Scheduled 작업의 trace 구조

- 실행일: 2026-12-23
- 환경: Spring Boot 3.5.16 / Spring Framework 6.2.19 / Java 21 / OTel Java Agent 2.34.0
- 재현: `./gradlew bootJar -PotelMode=micrometer && ./gradlew bootJar -PotelMode=agent` →
  `python -I scripts/experiment.py micrometer micrometer-vt agent agent-vt --tag 004 --jvm-arg=-Dapp.scheduled.enabled=true --scenarios wait:7`
- 원본 출력: `build/experiments/004-<mode>.json` (git 제외)

## 시나리오

order-service에 `app.scheduled.enabled=true`일 때만 켜지는 `@Scheduled(fixedDelay = 2s)` 작업을 둔다.
작업은 매 실행마다 다음 세 가지를 한다.
1. inventory-service `GET /inventory/1` 호출 (주입받은 `RestClient.Builder`로 만든 클라이언트)
2. `purchase_order` 건수 조회 (JPA)
3. 실행 번호, 스레드 이름, 가상 스레드 여부, `Span.current()` traceId를 로그로 남김

하네스는 요청을 보내지 않고 일정 시간 기다린 뒤, 그동안 생긴 trace를 분석한다(`wait:<초>` 시나리오).

| 모드 | 설정 |
|---|---|
| `micrometer` | 플랫폼 스레드 스케줄러 |
| `micrometer-vt` | `spring.threads.virtual.enabled=true` (Boot가 `SimpleAsyncTaskScheduler`로 바꿈) |
| `agent` | Java Agent |
| `agent-vt` | Java Agent + 가상 스레드 |

## 가설

| # | 가설 |
|---|---|
| S1 | micrometer 모드에서 실행마다 **새 root trace**가 생긴다. Boot의 `ScheduledTasksObservabilityAutoConfiguration`이 스케줄러에 `ObservationRegistry`를 연결하기 때문이다 |
| S2 | agent 모드에서도 실행마다 새 root trace가 생긴다 (Agent의 spring-scheduling 계측) |
| S3 | 작업 안의 HTTP 호출과 DB 조회는 그 실행의 root span 아래에 붙는다. inventory-service까지 같은 trace로 이어진다 |
| S4 | 실행끼리 context가 새지 않는다. N번 실행하면 서로 다른 trace N개가 생긴다 (스케줄러 스레드를 재사용해도 마찬가지) |
| S5 | 가상 스레드를 켜도 S1~S4는 같다 |

## 결과

분석 창(약 15초)에서 관찰한 스케줄 실행 trace다.

| 모드 | 실행 trace 수 | root span | trace당 span 수 | inventory까지 이어짐 | DB span |
|---|---|---|---|---|---|
| `micrometer` | 7 | `INTERNAL task stock-sync-job.sync-stock` | 3 | ✅ (창 경계 2건 제외) | 0 |
| `micrometer-vt` | 8 | 위와 같음 | 3 | ✅ (창 경계 1건 제외) | 0 |
| `agent` | 8 | `INTERNAL StockSyncJob.syncStock` (spring-scheduling-3.1) | 13 | ✅ 전부 | 4 |
| `agent-vt` | 7 | 위와 같음 | 13 | ✅ 전부 | 4 |

micrometer 모드의 실행 1건:
```
order INTERNAL task stock-sync-job.sync-stock
  └─ order CLIENT http get
       └─ inventory SERVER http get /inventory/{productId}
```
agent 모드의 실행 1건은 위 구조에 spring-data, hibernate, jdbc span이 더해져 13개다 (order의 `count`, inventory의 `findById`).

스케줄러 로그 (micrometer, 다른 모드도 같은 패턴):
```
scheduled tick run=1 thread=scheduling-1 virtual=false traceId=7899cbdf…
scheduled tick run=2 thread=scheduling-1 virtual=false traceId=430adc25…
scheduled tick run=3 thread=scheduling-1 virtual=false traceId=3292304c…
```
- 모든 실행이 같은 스레드(`scheduling-1`)에서 돌았지만 traceId는 실행마다 달랐다.
- `-vt` 모드는 스레드 이름은 같고 `virtual=true`였다. Boot가 스케줄러를 가상 스레드 기반으로 바꾼다.

### 분석 창 경계 문제 (전파 실패 아님)
micrometer 모드에서 inventory까지 이어지지 않은 것처럼 보인 실행이 있었다. 확인해 보니 두 경우 모두 분석 창 경계 문제였다.
- 창 시작 직전 실행: order 쪽 span은 창 이전에 export됐고, inventory 쪽 span만 창 안에 들어왔다. 트리에 "parent 미수신"으로 나온다.
- 창 끝 실행: order 쪽 span은 들어왔지만, inventory 쪽 span이 아직 export되지 않았다.
서비스마다 BatchSpanProcessor가 따로 돌아서 export 시점이 다르기 때문이다. 창 안에 온전히 들어온 실행은 전부 inventory까지 이어졌다. 하네스는 이 경우를 `complete`/`reaches_inventory`로 구분해서 보여 준다.

## 가설 판정

| # | 판정 | 근거 |
|---|---|---|
| S1 | ✅ 맞음 | 실행마다 `task stock-sync-job.sync-stock` INTERNAL root span이 생긴다. 설정은 따로 필요 없다 |
| S2 | ✅ 맞음 | 실행마다 `StockSyncJob.syncStock` INTERNAL root span이 생긴다 |
| S3 | ✅ 맞음 | 작업 안의 HTTP 호출이 root 아래에 붙고 inventory까지 같은 trace로 이어진다. DB span은 실험 001과 같다(agent만 생김) |
| S4 | ✅ 맞음 | 같은 스레드를 재사용해도 실행마다 traceId가 다르다. 이전 실행의 context가 남지 않는다 |
| S5 | ✅ 맞음 | 가상 스레드 모드도 결과가 같다 |

## 결론 / 설계 원칙

1. **`@Scheduled`는 두 모드 모두 설정 없이 실행마다 root trace를 만든다.** `@Async`(실험 003)와 달리 추가 설정이 필요 없다.
2. **span 이름이 모드마다 다르다.** micrometer는 `task <bean-name>.<method-kebab>`, agent는 `<Class>.<method>`다. 실험 002의 Kafka와 같은 문제로, 모드가 섞이면 이름 기준 쿼리가 깨진다.
3. **trace 양을 따로 관리해야 한다.** 이번처럼 2초 주기 작업 하나가 하루에 약 4만 3천 개의 trace를 만든다. 주기가 짧은 작업은 trace를 끄거나 샘플링을 낮추는 방안을 정해야 한다. micrometer는 `ObservationPredicate`로 `tasks.scheduled.execution`을 제외하고, agent는 `otel.instrumentation.spring-scheduling.enabled=false`를 쓰는 방법이 있다. 둘 다 아직 검증하지 않았다.
4. 여러 서비스에 걸친 trace를 분석할 때는 서비스마다 export 시점이 다르다는 점을 감안한다. "부모가 없는 span"이 보여도 바로 전파 실패로 판정하지 말고, 수집 시간을 늘려 다시 확인한다.

## 미검증 / 다음 실험 후보
- 주기가 짧은 작업의 trace 제외/샘플링 (micrometer: `ObservationPredicate`, agent: 계측 비활성화 프로퍼티)
- `@Scheduled` 안에서 `@Async`를 호출하는 경우 (실험 003의 decorator와 결합)
- 스케줄 작업 실행 시간과 지연을 메트릭(`tasks.scheduled.execution` timer)으로 볼 수 있는지
