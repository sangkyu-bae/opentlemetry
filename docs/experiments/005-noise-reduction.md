# 005. trace 노이즈 줄이기 (health check, 주기 작업)

- 실행일: 2026-12-23
- 환경: Spring Boot 3.5.16 / Micrometer Tracing 1.5.12 / OTel SDK 1.49.0 / OTel Java Agent 2.34.0 / Collector contrib 0.167.0
- 재현 (앱 수준 ①②): `python -I scripts/experiment.py micrometer micrometer-noise-obs micrometer-noise-sampler agent agent-noise-disable --tag 005 --jvm-arg=-Dapp.scheduled.enabled=true --scenarios mixed:12`
- 재현 (Collector ③): `OTELCOL_CONFIG=config-noise.yaml docker compose -f infra/docker-compose.yml up -d otel-collector` →
  `python -I scripts/experiment.py micrometer agent --tag 005-collector --flush-wait 15 --jvm-arg=-Dapp.scheduled.enabled=true --scenarios mixed:12` →
  끝나면 `docker compose -f infra/docker-compose.yml up -d otel-collector`로 기본 설정 복구
- 원본 출력: `build/experiments/005-<mode>.json`, `005-collector-<mode>.json` (git 제외)

## 배경

실험 001~004에서 두 종류의 노이즈 trace가 계속 보였다.
- `/actuator/health` 요청: 쿠버네티스 probe처럼 자주 호출되면 trace 대부분을 차지한다
- 주기가 짧은 `@Scheduled` 작업: 2초 주기 작업 하나가 하루에 trace를 약 4만 3천 개 만든다 (실험 004)

목표는 **업무 trace(`POST /orders`)는 그대로 두고 노이즈 trace만 없애는 것**이다. 메트릭이 함께 사라지는지도 본다.
노이즈를 없앨 수 있는 위치는 세 군데다.

| 계층 | micrometer 모드 | agent 모드 |
|---|---|---|
| ① 계측 자체를 끔 | `ObservationPredicate`(actuator 경로), `management.observations.enable.tasks.scheduled.execution=false` | `otel.instrumentation.spring-scheduling.enabled=false` |
| ② SDK Sampler | span 이름으로 root를 버리는 `Sampler` 빈 | (이번 실험에서 제외: 확장 jar 필요) |
| ③ Collector | `tail_sampling`의 drop 정책으로 trace 통째로 버림 | 같음 |

## 시나리오

`mixed:<초>`: 정해진 시간 동안 1초마다 서비스 3개의 `/actuator/health`를 호출하고, 중간에 `POST /orders`를 1건 보낸다. 그동안 스케줄 작업(2초 주기, `app.scheduled.enabled=true`)도 돈다.
분석 창 안의 trace를 root span 기준으로 분류해 센다.

| 분류 | 기준 |
|---|---|
| health | root가 `/actuator` 경로의 SERVER span |
| scheduled | root가 스케줄 작업 span |
| business | `POST /orders` SERVER span이 있는 trace |
| other | 그 밖의 root (계측을 끈 뒤 고아가 된 하위 span 등) |

## 가설

| # | 가설 |
|---|---|
| N1 | micrometer ①: actuator `ObservationPredicate`와 `observations.enable` 프로퍼티로 health/scheduled trace가 사라진다. 대신 **같은 이름의 메트릭(`http.server.requests`의 actuator 경로, `tasks.scheduled.execution`)도 함께 사라진다** |
| N2 | micrometer ②: 이름 기반 `Sampler`는 기대대로 동작하지 않는다. Micrometer bridge가 span을 이름 없이 시작한 뒤 나중에 이름을 붙이기 때문에, sampler가 판단할 때는 이름이 비어 있다 |
| N3 | agent ①: spring-scheduling 계측을 끄면 scheduled root span은 사라지지만, **그 아래의 HTTP/JDBC span이 각각 새 root trace가 되어** 오히려 trace 수가 늘 수 있다 |
| N4 | ③ Collector `tail_sampling` drop 정책은 두 모드 모두에서 health/scheduled trace를 통째로 버리고 business trace는 남긴다. 메트릭은 영향받지 않는다 |
| N5 | 어떤 방식을 쓰든 business trace는 inventory까지 이어진 채로 남는다 |

## 결과

분석 창(약 20초) 동안 health 호출 36회(1초 × 12회 × 서비스 3개), 스케줄 실행 약 10회, 업무 요청 1건이 있었다.

### trace 수

| 방식 | health | scheduled | business | other | 업무 trace가 inventory까지 이어짐 |
|---|---|---|---|---|---|
| micrometer (기준) | 36 | 9 | 1 | 1 | ✅ |
| ① micrometer: `ObservationPredicate` + `observations.enable` | **0** | **0** | 1 | **13** | ✅ |
| ② micrometer: 이름 기반 `Sampler` | 36 | 10 | 1 | 0 | ✅ (효과 없음) |
| agent (기준) | 36 | 10 | 1 | 0 | ✅ |
| ① agent: `spring-scheduling.enabled=false` | 36 | **0** | 1 | **20** | ✅ |
| ③ Collector `tail_sampling` + micrometer | **0** | **0** | 1 | **0** | ✅ |
| ③ Collector `tail_sampling` + agent | **0** | **0** | 1 | **0** | ✅ |

- 기준(micrometer)의 other 1건은 분석 창 경계에서 잘린 스케줄 실행이다 (실험 004와 같은 현상).
- ①에서 **other가 늘어난 이유**: 스케줄 root span을 끄자 그 아래 span이 각각 새 root가 됐다.
  - micrometer: `order-service CLIENT http get`(inventory 호출)이 root가 되어, 실행마다 trace가 1개씩 계속 생겼다.
  - agent: `CLIENT GET`과 `PurchaseOrderRepository.count`가 각각 root가 되어, 실행마다 trace가 **2개**로 늘었다 (10 → 20).

### ②가 효과 없는 이유
sampler가 판단 시점에 본 값을 로그로 남겼다.
```
[order-service]     name='<unspecified span name>' kind=SERVER   attributeKeys=[]
[order-service]     name='<unspecified span name>' kind=INTERNAL attributeKeys=[]
[inventory-service] name='<unspecified span name>' kind=SERVER   attributeKeys=[]
```
Micrometer bridge는 span을 **이름과 attribute 없이** 시작하고, 나중에 채운다. 그래서 sampler는 kind 말고는 판단할 근거가 없다. 직접 OTel API로 만든 `diagnostics.probe` span만 이름이 보였다.

### 메트릭 영향

| 방식 | `/actuator/health` http 메트릭 | `tasks.scheduled.execution` 메트릭 |
|---|---|---|
| micrometer (기준) | 있음 | 있음 |
| ① micrometer | **사라짐** (notification-service는 health 말고 http 메트릭이 없어서 메트릭 자체가 안 나옴) | **사라짐** |
| ② micrometer | 있음 | 있음 |
| agent / ① agent | 있음 | (agent는 원래 없음) |
| ③ Collector | 있음 | 있음 |

## 가설 판정

| # | 판정 | 근거 |
|---|---|---|
| N1 | ✅ 맞음 + 예상 못 한 부작용 | health/scheduled trace는 0이 됐고, 같은 이름의 메트릭도 함께 사라졌다. 그런데 scheduled 아래의 HTTP client span이 새 root가 되어 노이즈가 **모양만 바뀌어** 남았다 |
| N2 | ✅ 맞음 | sampler가 판단할 때 이름은 `<unspecified span name>`, attribute는 비어 있다 |
| N3 | ✅ 맞음 | scheduled 10 → 0, 대신 고아 root 20개. trace 수가 2배로 늘었다 |
| N4 | ✅ 맞음 | 두 모드 모두 노이즈 0, 업무 trace와 메트릭은 그대로. 버린 trace의 inventory 쪽 span까지 함께 버려졌다 |
| N5 | ✅ 맞음 | 모든 방식에서 업무 trace가 inventory까지 이어진 채로 남았다 |

## 결론 / 설계 원칙

1. **노이즈는 Collector에서 trace 단위로 거른다.** 이번에 시험한 방법 중에서 모드와 상관없이 동작하고, 업무 trace와 메트릭을 건드리지 않고, 고아 trace를 만들지 않은 것은 `tail_sampling` drop 정책뿐이었다. 필터 규칙을 앱마다 넣지 않고 한 곳에서 관리할 수 있다는 장점도 있다.
2. **"root 계측만 끄기"는 노이즈를 없애지 못한다.** 스케줄 작업처럼 하위 호출이 있는 root를 끄면 하위 span이 고아 root로 흩어져서, 오히려 trace가 늘거나 분석하기 더 어려워진다 (micrometer ①, agent ① 모두).
3. **micrometer 모드에서 Observation을 끄면 메트릭도 같이 꺼진다.** trace만 줄이려는 목적이라면 `ObservationPredicate`나 `management.observations.enable`은 맞지 않다. health check처럼 하위 호출이 없고 메트릭도 필요 없는 경우에만 쓴다.
4. **micrometer 모드에서 Observation이 만드는 span은 Sampler로 이름이나 attribute를 보고 거를 수 없다.** 판단 시점에 쓸 수 있는 정보는 kind와 부모 context뿐이다. OTel API로 직접 만든 span은 이름이 보이지만, HTTP, 스케줄, Kafka 같은 프레임워크 span은 모두 Observation이 만든다.
5. Collector 방식에도 비용이 있다. 이번 실험은 단일 Collector라서 확인하지 않았지만, 다음 두 가지를 감안해야 한다.
   - 앱은 버려질 span까지 생성하고 내보낸다.
   - `tail_sampling`은 trace의 모든 span이 같은 Collector 인스턴스에 모여야 한다. Collector를 여러 대 둘 때는 traceId 기준으로 라우팅하는 앞단이 필요하다(일반적으로 알려진 제약).

## 미검증 / 다음 실험 후보
- kind만으로 판단하는 Sampler (예: 부모가 없는 INTERNAL root는 버림)의 효과와 부작용
- Collector `filter` processor(span 단위 삭제)와 `tail_sampling`(trace 단위)의 차이
- Collector 여러 대 + `loadbalancing` exporter 구성에서의 `tail_sampling`
- agent의 경로 기반 제외 방법 (확장 jar 또는 declarative config 샘플러)
