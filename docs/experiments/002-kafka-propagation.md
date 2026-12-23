# 002. Kafka 비동기 메시징의 trace context 전파

- 실행일: 2026-12-23
- 환경: Spring Boot 3.5.16 / spring-kafka 3.3.16 / kafka-clients 3.9.2 / Kafka broker 4.3.2 (KRaft) / OTel Java Agent 2.34.0
- 재현: `./gradlew bootJar -PotelMode=micrometer && ./gradlew bootJar -PotelMode=agent` → `python -I scripts/experiment.py micrometer micrometer-kafka-obs agent --tag 002 --scenarios "client=builder&manual=observation"`
- 원본 출력: `build/experiments/002-<mode>.json` (git 제외)

## 시나리오

`POST /orders` → order-service 가 주문 저장 후 `KafkaTemplate` 으로 `order-placed` 토픽에 이벤트 발행
→ notification-service `@KafkaListener` 가 소비하고, 수신한 레코드 헤더 이름과 현재 traceId 를 로그로 남긴다.

| 모드 | 설정 |
|---|---|
| `micrometer` | Boot 기본값 (`spring.kafka.template/listener.observation-enabled` 미설정 = false) |
| `micrometer-kafka-obs` | 위 + `spring.kafka.template.observation-enabled=true`, `spring.kafka.listener.observation-enabled=true` |
| `agent` | Java Agent (kafka-clients / spring-kafka 자동 계측) |

## 가설

| # | 가설 |
|---|---|
| K1 | `micrometer` 기본값에서는 PRODUCER/CONSUMER span 이 없고, 레코드에 `traceparent` 헤더가 실리지 않는다. 소비 측 로그의 traceId 는 비어 있다 |
| K2 | `micrometer-kafka-obs` 에서는 PRODUCER span(order) → CONSUMER span(notification)이 **같은 trace 의 부모-자식**으로 이어진다 |
| K3 | `agent` 에서도 같은 trace 로 이어진다. 단 Agent 는 소비 측에 receive/process span 구조를 만들 수 있어 트리 모양이 micrometer 와 다르다 |
| K4 | 전파 수단은 레코드 헤더의 W3C `traceparent` 다 (두 모드 공통) |
| K5 | 소비자 처리(비동기)는 HTTP 응답 이후에 끝나므로, 같은 trace 라도 trace 의 총 시간이 HTTP 요청 시간보다 길어진다 |

## 결과

### micrometer (Boot 기본값)
```
order SERVER http post /orders
  └─ order INTERNAL inventory.reserve → CLIENT → inventory SERVER
(notification-service span 없음)
```
- 소비 측 로그: `headers=[] traceparent=null currentTraceId=00000000000000000000000000000000`
- 메시지는 정상 소비됐다. 전파 정보만 사라졌다

### micrometer-kafka-obs (`spring.kafka.{template,listener}.observation-enabled=true`)
```
order SERVER http post /orders                      +0.0 ~ 354.9ms
  ├─ order PRODUCER order-placed send               +261.5 ~ 363.7ms
  │    └─ notification CONSUMER order-placed receive +423.3 ~ 454.8ms
  └─ order INTERNAL inventory.reserve → ...
```
- 소비 측 로그: `headers=[traceparent] traceparent=00-e07ab9b4…-a9986da8…-01 currentTraceId=e07ab9b4…` → 소비 로직 안의 `Span.current()`가 같은 trace를 가리킨다

### agent
```
order SERVER POST /orders                             +0.0 ~ 653.5ms
  ├─ order PRODUCER order-placed publish  (kafka-clients-0.11)   +613.4 ~ 682.1ms
  │    └─ notification CONSUMER order-placed process (spring-kafka-2.7) +728.0 ~ 749.4ms
  └─ ... (HTTP, JDBC 생략)
```
- 소비 측 로그: `headers=[traceparent] traceparent=00-bc73729b…-163a1dac…-03 currentTraceId=bc73729b…`
- 소비 측 span은 `process` 하나뿐이다. 별도의 `receive` span은 없다 (Agent의 receive telemetry는 실험 기능이라 기본으로 꺼져 있음)
- trace flags가 `03`이다 (micrometer는 `01`). W3C Trace Context Level 2의 random trace-id 플래그(02)가 sampled(01)에 더해진 값으로 해석했다. Agent 소스로는 확인하지 않았다

## 가설 판정

| # | 판정 | 근거 |
|---|---|---|
| K1 | ✅ 맞음 | PRODUCER/CONSUMER span 0개, 헤더 없음, 소비 측 traceId가 전부 0 |
| K2 | ✅ 맞음 | CONSUMER `receive`의 부모가 PRODUCER `send`이고, 같은 trace다 |
| K3 | ✅ 맞음 (예상보다 단순) | 같은 trace로 이어지고, `process` span이 producer의 자식이다. span 이름(`publish`/`process` vs `send`/`receive`)과 계측 scope가 micrometer와 다르다 |
| K4 | ✅ 맞음 | 두 모드 모두 레코드 헤더가 `traceparent` 하나뿐이다 (baggage를 안 써서 `tracestate`/`baggage` 헤더도 없음) |
| K5 | ✅ 맞음 | CONSUMER는 SERVER span이 끝난 뒤에 시작한다. PRODUCER span도 SERVER보다 늦게 끝난다(브로커 ack가 비동기라서). trace 전체 시간은 HTTP 응답 시간보다 길다 |

## 하네스 문제와 수정 (재현할 때 주의)
- 첫 실행에서 `micrometer-kafka-obs`와 `agent`의 소비가 분석 창 안에 들어오지 않았다. 원인은 Windows의 `Popen.terminate()`가 강제 종료라는 점이다. 앞 실행의 consumer가 group을 떠나지 못해서, 다음 실행의 consumer가 `session.timeout.ms`(기본 45초) 동안 파티션을 할당받지 못했다.
- 이렇게 고쳤다. 종료는 `/actuator/shutdown`으로 정상 종료하고, 요청은 `partitions assigned` 로그가 나온 뒤에 보낸다.
- 처리되지 못한 메시지는 다음 실행이 시작될 때 소비된다 (`auto-offset-reset: earliest`). 그래서 소비 측 로그 파일에는 이전 key가 섞여 있을 수 있다. 판정은 해당 시나리오의 key로만 했다.

## 결론 / 설계 원칙

1. **micrometer 모드에서 Kafka 전파는 기본으로 꺼져 있다.** `spring.kafka.template.observation-enabled`와 `spring.kafka.listener.observation-enabled`를 **둘 다** 켜야 한다. 끊겨도 에러가 나지 않고 메시지도 정상 처리되기 때문에, 운영 중에는 끊긴 것을 알아차리기 어렵다.
2. 이 프로퍼티는 Boot가 자동 구성한 `KafkaTemplate`과 listener container factory에만 적용된다. 템플릿이나 factory를 직접 만들면 `setObservationEnabled(true)`를 따로 호출해야 한다. 이 부분은 아직 검증하지 않았다. HTTP의 `RestClient.create()`와 같은 함정일 것으로 본다.
3. 비동기 경계를 넘는 trace에서는 **root span의 시간이 곧 전체 처리 시간이 아니다.** "요청 처리 시간" 대시보드는 SERVER span 기준으로, "이벤트 처리 지연"은 PRODUCER 시작부터 CONSUMER 종료까지로 따로 봐야 한다.
4. 두 모드의 span 이름이 다르다(`send`/`receive` vs `publish`/`process`). 모드를 바꾸거나 서비스마다 모드가 섞이면 span 이름 기준 쿼리와 알람이 깨진다. 모드는 서비스 전체에서 하나로 통일한다는 원칙(실험 001)을 다시 한번 뒷받침한다.

## 미검증 / 다음 실험 후보
- 직접 생성한 `KafkaTemplate` / `ConcurrentKafkaListenerContainerFactory`의 전파 여부
- batch listener에서 레코드별 부모를 잡는 방식 (span link가 생기는지)
- producer와 consumer가 서로 다른 모드일 때 (예: order=agent, notification=micrometer). `traceparent`가 표준이라 이어질 것으로 예상하지만 미확인
- 소비 실패 → 재시도/DLT 경로의 trace 구조
