# 테스트 가이드

실험 001~005를 직접 재현하고 결과를 판정하는 방법을 정리한 문서입니다.
테스트 방법은 두 가지입니다.

| 방법 | 용도 | 도구 |
|---|---|---|
| **자동 하네스** | 모드별 결과를 같은 조건에서 비교·판정 | `scripts/experiment.py` |
| **수동 테스트** | 요청 하나를 직접 보내고 Grafana에서 trace를 눈으로 확인 | `bootRun` + `curl` + Grafana |
| **compose 전체 스택** | 서비스까지 컨테이너로 띄워서 확인 (JDK 불필요) | [`TESTING-COMPOSE.md`](TESTING-COMPOSE.md) |
| **eBPF 서버 감시** | VM에 SSH로 접속해 명령을 실행하고 Grafana에서 추적 | [`TESTING-EBPF.md`](TESTING-EBPF.md) |

> compose로 띄운 서비스가 남아 있으면 포트(8091~8093)가 겹쳐서 하네스와 bootRun이 실패합니다. 먼저 서비스 컨테이너를 내리세요 (`/deploy-apps stop`).

이 문서의 명령은 모두 2026-12-23에 `main`(실험 004 merge 후)에서 직접 실행해 확인했습니다.

---

## 1. 사전 준비

### 1.1 필요한 것
- Docker Desktop (Docker Compose v2)
- JDK 21: PATH에 `java`가 없어도 됩니다. Gradle이 받아 둔 JDK를 `JAVA_HOME`으로 지정합니다.
- Python 3.10 이상 (하네스는 표준 라이브러리만 사용)

### 1.2 JAVA_HOME 지정
터미널을 열 때마다 지정합니다.

```bash
# Git Bash
export JAVA_HOME="$HOME/.gradle/jdks/eclipse_adoptium-21-amd64-windows.2"
```
```powershell
# PowerShell
$env:JAVA_HOME = "$env:USERPROFILE\.gradle\jdks\eclipse_adoptium-21-amd64-windows.2"
```

PowerShell에서는 `./gradlew` 대신 `.\gradlew.bat`, `curl` 대신 `curl.exe`를 씁니다. 아래 예시는 Git Bash 기준입니다.

### 1.3 인프라 기동
```bash
docker compose -f infra/docker-compose.yml up -d
docker compose -f infra/docker-compose.yml ps     # 7개 컨테이너가 모두 running 이어야 함
```

| 구성 요소 | 주소 | 비고 |
|---|---|---|
| Grafana | http://localhost:3000 | 로그인 없음 (익명 Admin) |
| OTel Collector | 4317 (gRPC), 4318 (HTTP) | 받은 원본을 `infra/otel-collector/data/*.jsonl`에 기록 |
| Tempo | http://localhost:3200 | trace 저장 |
| Prometheus | http://localhost:9090 | metric 저장 |
| Loki | http://localhost:3100 | log 저장 (agent 모드만 로그를 보냄) |
| PostgreSQL | localhost:5432 | db/user/password 모두 `otel` |
| Kafka | localhost:9092 | KRaft 단일 노드 |

### 1.4 서비스 포트
| 서비스 | 포트 |
|---|---|
| order-service | 8091 |
| inventory-service | 8092 |
| notification-service | 8093 |

로컬 8081은 다른 프로세스가 쓰고 있어서 809x를 사용합니다.

### 1.5 jar 빌드
계측 모드에 따라 **의존성 자체가 바뀌기** 때문에, 모드마다 jar를 따로 빌드합니다. jar 파일 이름에 모드가 붙습니다(`order-service-agent.jar` 등).

```bash
./gradlew bootJar -PotelMode=micrometer        # 001~004 전부 필요
./gradlew bootJar -PotelMode=agent             # 001~004 전부 필요
./gradlew bootJar -PotelMode=both              # 001만 필요
./gradlew bootJar -PjdbcObservation=true       # 001만 필요 (micrometer-jdbc jar)
./gradlew downloadAgent                        # agent 모드용 jar → infra/agent/
```

> `./gradlew clean`을 하면 모드별 jar가 모두 지워집니다. 하네스가 `... jar 없음: ./gradlew bootJar -PotelMode=...` 오류를 내면 안내된 명령으로 다시 빌드합니다.

---

## 2. 자동 하네스 사용법

### 2.1 하네스가 하는 일
모드 하나마다 아래 순서로 진행합니다.
1. 서비스 3개를 해당 모드의 jar로 띄운다 (agent 계열은 `-javaagent`와 `OTEL_*` 환경 변수 포함)
2. health 체크와 Kafka 파티션 할당(`partitions assigned` 로그)을 기다린다
3. 시나리오마다 요청을 1건 보내고 8초 기다린 뒤, Collector가 그동안 새로 기록한 span만 읽는다
4. span 트리와 판정용 요약(JSON)을 출력한다
5. `/actuator/shutdown`으로 서비스를 정상 종료한다

### 2.2 옵션
```
python -I scripts/experiment.py <모드...> [--scenarios <시나리오...>] [--tag <접두사>] [--jvm-arg=<JVM 옵션>]
```

| 옵션 | 설명 |
|---|---|
| 모드 | `micrometer`, `micrometer-jdbc`, `micrometer-kafka-obs`, `micrometer-ctx`, `micrometer-vt`, `micrometer-vt-ctx`, `micrometer-noise-obs`, `micrometer-noise-sampler`, `agent`, `agent-vt`, `agent-noise-disable`, `both` |
| `--scenarios` | 기본값은 실험 001의 3개 시나리오. 형식은 네 가지: `client=..&manual=..` → `POST /orders?...`, `/경로` → order-service에 그 경로로 POST, `wait:<초>` → 요청 없이 대기, `mixed:<초>` → health 반복 호출 + 업무 요청 1건 |
| `--tag` | 결과 파일 접두사 (예: `002` → `002-agent.json`) |
| `--jvm-arg` | 모든 서비스에 붙일 JVM 옵션. 반드시 `=`로 붙여 씁니다 (`--jvm-arg=-Dk=v`) |
| `--flush-wait` | 요청 뒤 span을 모으는 대기 시간(초, 기본 8). Collector `tail_sampling`을 쓸 때는 15 |

### 2.3 결과물
| 경로 | 내용 |
|---|---|
| 콘솔 | 시나리오별 span 트리, 요약 JSON, `/debug/otel` 진단, 관련 애플리케이션 로그 |
| `build/experiments/<tag>-<mode>.json` | 위 내용 전체 (판정은 이 파일로) |
| `build/experiments/logs/<mode>-<service>.log` | 서비스 콘솔 로그 원본 |

### 2.4 span 트리 읽는 법
```
trace 5241788d5400…
  - order-service INTERNAL task stock-sync-job.sync-stock  <boot-sdk | org.springframework.boot>
    - order-service CLIENT   http get  <boot-sdk | org.springframework.boot>
      - inventory-service SERVER   http get /inventory/{productId}  <boot-sdk | org.springframework.boot>
```
- 들여쓰기는 부모-자식 관계입니다.
- `<출처 | 계측 scope>`: 출처가 `agent`면 Java Agent가, `boot-sdk`면 Spring Boot가 구성한 SDK가 만든 span입니다.
- `[db]`는 DB span, `links→[...]`는 span link입니다.
- `(parent 미수신)`은 부모 span이 분석 창 안에 없다는 뜻입니다 (8절 참고).

---

## 3. 실험 001: 계측 모드별 trace 구조 (HTTP + JPA)

**무엇을 보나**: 같은 요청이 모드별로 어떤 span 트리를 만드는지, 수동 span이 어디에 붙는지, `RestClient.create()`가 전파를 끊는지, Global `OpenTelemetry`가 누구인지.

### 자동
```bash
python -I scripts/experiment.py micrometer agent both micrometer-jdbc
```
시나리오 3개(`client=builder&manual=otel`, `client=raw&manual=otel`, `client=builder&manual=observation`)가 자동으로 돕니다. 소요 시간은 약 5분입니다.

### 판정 기준
`build/experiments/<mode>.json`의 `scenarios.<시나리오>.summary`와 `diagnostics`를 봅니다.

| 확인 항목 | 볼 곳 | 기대값 |
|---|---|---|
| raw 클라이언트 전파 | `client=raw…` 의 `single_trace_across_services` | micrometer: `false`, agent: `true` |
| 수동 OTel span 위치 | `client=builder&manual=otel` 트리 | micrometer: `inventory.reserve`와 `http post`가 **형제**. agent: `inventory.reserve` 아래에 CLIENT |
| Observation 수동 span | `manual=observation` 트리 | micrometer: `inventory.reserve` 아래에 CLIENT. agent: `inventory.reserve` 없음 |
| DB span | `db_spans` | micrometer: 0, micrometer-jdbc: 1 이상, agent: 1 이상 |
| 중복 span | `both` 의 `order_server_spans` | 2 (agent + boot-sdk) |
| Global 상태 | `diagnostics.<svc>.globalTracerProducesValidSpan` | micrometer: `false`(no-op), agent: `true` |

### 수동
서비스를 띄우는 방법은 7절을 참고합니다. 띄운 뒤:
```bash
curl -X POST "localhost:8091/orders?client=builder&manual=otel" -H 'Content-Type: application/json' -d '{"productId":1,"quantity":1}'
curl -X POST "localhost:8091/orders?client=raw&manual=otel"     -H 'Content-Type: application/json' -d '{"productId":1,"quantity":1}'
curl localhost:8091/debug/otel      # OpenTelemetry 빈, Global, Agent 부착 여부
```

---

## 4. 실험 002: Kafka 전파

**무엇을 보나**: 주문 이벤트가 Kafka를 거쳐 notification-service에서 소비될 때 trace가 이어지는지.

### 자동
```bash
python -I scripts/experiment.py micrometer micrometer-kafka-obs agent --tag 002 \
  --scenarios "client=builder&manual=observation"
```

### 판정 기준
`build/experiments/002-<mode>.json`의 `summary.kafka`와 소비 측 로그를 봅니다.

| 확인 항목 | 볼 곳 | micrometer | micrometer-kafka-obs | agent |
|---|---|---|---|---|
| PRODUCER span | `kafka.producer_spans` | 없음 | `order-placed send` | `order-placed publish` |
| CONSUMER span | `kafka.consumer_spans` | 없음 | `order-placed receive` | `order-placed process` |
| 소비가 같은 trace | `kafka.notification_in_order_trace` | `false` | `true` | `true` |
| 전파 헤더 | 로그 `order event received … headers=` | `[]` | `[traceparent]` | `[traceparent]` |

로그 확인:
```bash
grep -a "order event received" build/experiments/logs/agent-notification-service.log
```
> 이전 실행에서 처리되지 못한 메시지가 다음 실행이 시작될 때 함께 소비될 수 있습니다(`auto-offset-reset: earliest`). 판정은 해당 시나리오 응답의 주문 id와 같은 `key`의 로그로만 합니다.

### 수동
micrometer 모드는 Kafka 전파가 **기본으로 꺼져** 있습니다. 직접 띄울 때 켜려면 order-service와 notification-service에 프로퍼티를 넘깁니다.
```bash
./gradlew :order-service:bootRun -PotelMode=micrometer \
  --args='--spring.kafka.template.observation-enabled=true --spring.kafka.listener.observation-enabled=true'
```
notification-service에도 같은 `--args`를 줍니다.

---

## 5. 실험 003: @Async, 가상 스레드

**무엇을 보나**: 비동기 실행기 4종(`@Async`, `Thread.ofVirtual().start`, `newVirtualThreadPerTaskExecutor`, `CompletableFuture.runAsync`)에서 context가 이어지는지.

### 자동
```bash
python -I scripts/experiment.py micrometer micrometer-ctx micrometer-vt micrometer-vt-ctx agent agent-vt --tag 003 \
  --scenarios "/async-probe?kind=spring-async" "/async-probe?kind=virtual-thread" \
              "/async-probe?kind=vt-executor" "/async-probe?kind=completable-future"
```
6개 모드 × 4개 시나리오로 약 8분 걸립니다. 백그라운드로 돌리는 것을 권장합니다.

### 판정 기준
`build/experiments/003-<mode>.json`의 `summary.async[0]`을 봅니다.

| 필드 | 의미 |
|---|---|
| `parent` | `order-service SERVER … /async-probe`면 전파됨, `null`이면 새 root trace(끊김) |
| `inherited_trace_id_valid` | 작업이 시작될 때 `Span.current()`가 유효했는지. `parent`와 항상 같은 결론이어야 함 |
| `thread`, `virtual` | 실제 실행 스레드와 가상 스레드 여부 |

기대 결과 (✅ 전파, ❌ 끊김):

| kind \ 모드 | micrometer | -ctx | -vt | -vt-ctx | agent | agent-vt |
|---|---|---|---|---|---|---|
| `spring-async` | ❌ | ✅ | ❌ | ✅ | ✅ | ✅ |
| `virtual-thread` | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |
| `vt-executor` | ❌ | ❌ | ❌ | ❌ | ✅ | ✅ |
| `completable-future` | ❌ | ❌ | ❌ | ❌ | ✅ | ✅ |

> ⚠️ **로그에 traceId가 찍혔다고 전파된 것이 아닙니다.** context가 끊겨도 `async.work`가 새 root trace를 만들기 때문에, micrometer 모드 로그에는 traceId가 채워집니다. 반드시 요청 traceId와 **같은지**를 비교합니다.

### 수동
```bash
# decorator 켜기: --args='--app.async.context-propagation=true'
# 가상 스레드 켜기: --args='--spring.threads.virtual.enabled=true'
curl -X POST "localhost:8091/async-probe?kind=spring-async"
# 응답의 requestTraceId 와 order-service 로그 "async work … inheritedTraceId=" 를 비교
```

---

## 6. 실험 004: @Scheduled

**무엇을 보나**: 스케줄 작업이 실행마다 새 trace를 만드는지, 작업 안의 HTTP 호출이 그 trace 아래에 붙는지, 실행끼리 context가 섞이지 않는지.

스케줄 작업은 다른 실험에 노이즈가 되지 않도록 `app.scheduled.enabled=true`일 때만 켜집니다.

### 자동
```bash
python -I scripts/experiment.py micrometer micrometer-vt agent agent-vt --tag 004 \
  --jvm-arg=-Dapp.scheduled.enabled=true --scenarios wait:7
```

### 판정 기준
`build/experiments/004-<mode>.json`의 `summary.scheduled`를 봅니다.

| 필드 | 기대값 |
|---|---|
| `trace_count` | 7~8 (2초 주기 × 분석 창 약 15초) |
| `root_names` | micrometer: `INTERNAL task stock-sync-job.sync-stock`, agent: `INTERNAL StockSyncJob.syncStock` |
| `runs[].reaches_inventory` | `complete: true`인 실행은 전부 `true` |
| 실행마다 다른 traceId | 로그 `scheduled tick run=N … traceId=`가 run마다 다름 |

> 창의 처음이나 끝에 걸린 실행은 `reaches_inventory: false`나 `(parent 미수신)`으로 보일 수 있습니다. 이것은 전파 실패가 아닙니다 (8절 참고).

### 수동
```bash
./gradlew :order-service:bootRun -PotelMode=micrometer --args='--app.scheduled.enabled=true'
# 로그에서 "scheduled tick" 확인 → Grafana에서 해당 traceId 검색
```

---

## 6-1. 실험 005: 노이즈 줄이기

**무엇을 보나**: health check와 주기 작업 trace를 없애는 방법 세 가지(계측 끄기, Sampler, Collector)를 비교합니다. 업무 trace와 메트릭이 남는지도 함께 봅니다.

`mixed:<초>` 시나리오는 1초마다 서비스 3개의 `/actuator/health`를 호출하고, 중간에 `POST /orders`를 1건 보냅니다. 스케줄 작업도 함께 켭니다.

### 자동 (앱 수준)
```bash
python -I scripts/experiment.py micrometer micrometer-noise-obs micrometer-noise-sampler agent agent-noise-disable \
  --tag 005 --jvm-arg=-Dapp.scheduled.enabled=true --scenarios mixed:12
```

### 자동 (Collector 수준)
Collector 설정을 바꿔서 돌리고, **끝나면 반드시 되돌립니다.**
```bash
OTELCOL_CONFIG=config-noise.yaml docker compose -f infra/docker-compose.yml up -d otel-collector
docker inspect otel-lab-otel-collector-1 --format '{{json .Args}}'   # config-noise.yaml 인지 확인
python -I scripts/experiment.py micrometer agent --tag 005-collector --flush-wait 15 \
  --jvm-arg=-Dapp.scheduled.enabled=true --scenarios mixed:12
docker compose -f infra/docker-compose.yml up -d otel-collector      # 기본 설정 복구
```
PowerShell에서는 `$env:OTELCOL_CONFIG = "config-noise.yaml"`로 지정하고, 복구할 때는 `Remove-Item Env:OTELCOL_CONFIG` 후 다시 `up -d` 합니다.
`--flush-wait 15`는 `tail_sampling`이 trace를 5초 동안 모은 뒤 내보내기 때문에 필요합니다.

### 판정 기준
`summary.noise`와 `summary.metrics`를 봅니다.

| 방식 | health | scheduled | other | 메트릭 |
|---|---|---|---|---|
| 기준 (`micrometer`, `agent`) | 36 | 9~10 | 0~1 | 그대로 |
| `micrometer-noise-obs` | 0 | 0 | 10 이상 (고아 HTTP client root) | `/actuator/health`, `tasks.scheduled.execution` 사라짐 |
| `micrometer-noise-sampler` | 36 | 9~10 | 0 | 그대로 (효과 없음) |
| `agent-noise-disable` | 36 | 0 | 약 20 (고아 root) | 그대로 |
| Collector + 두 모드 | 0 | 0 | 0 | 그대로 |

- `business`는 모든 경우 1이고, `business_reaches_inventory`는 `[true]`여야 합니다.
- `micrometer-noise-sampler`에서는 서비스 로그의 `sampler saw root name='<unspecified span name>'`이 이 방식이 동작하지 않는 근거입니다.

### 관련 프로퍼티
| 프로퍼티 | 효과 |
|---|---|
| `app.noise.exclude-actuator=true` | `/actuator` 요청의 Observation을 끔 (`ObservationPredicate`) |
| `management.observations.enable.tasks.scheduled.execution=false` | 스케줄 Observation을 끔 |
| `app.noise.sampler=true` | 이름 기반 `Sampler` 빈 등록 (micrometer 모드만) |
| `otel.instrumentation.spring-scheduling.enabled=false` | Agent의 스케줄 계측을 끔 |

---

## 7. 수동 테스트 (bootRun + Grafana)

### 7.1 서비스 띄우기
터미널 3개에서 각각 실행합니다 (같은 프로젝트에서 동시에 실행해도 됩니다).
```bash
./gradlew :inventory-service:bootRun -PotelMode=micrometer
./gradlew :order-service:bootRun -PotelMode=micrometer
./gradlew :notification-service:bootRun -PotelMode=micrometer
```
- `-PotelMode=agent`로 바꾸면 Agent가 자동으로 부착됩니다 (`downloadAgent`도 자동 실행). `curl localhost:8092/debug/otel`의 `javaAgentAttached: true`로 확인할 수 있습니다.
- 실험별 프로퍼티는 `--args='--키=값 --키=값'`으로 넘깁니다.
- 종료는 Ctrl+C나 `curl -X POST localhost:<port>/actuator/shutdown`으로 합니다. **프로세스를 강제 종료하지 않습니다** (8절 Kafka 항목).

### 7.2 요청 보내고 traceId 찾기
```bash
curl -X POST localhost:8091/orders -H 'Content-Type: application/json' -d '{"productId":1,"quantity":2}'
```
- **micrometer 모드**: 콘솔 로그의 `[traceId-spanId]` 부분에 traceId가 찍힙니다.
  ```
  ... [order-service] [nio-8091-exec-1] [2fbccaf081d4195176f2a6cbbdf7f833-…] … order placed id=24 …
  ```
- **agent 모드**: 콘솔 로그에 traceId가 찍히지 않습니다. Grafana의 Loki에서 찾거나 Tempo에서 검색합니다.

### 7.3 Grafana에서 확인
http://localhost:3000 → Explore
- **Tempo**: traceId를 붙여 넣어 조회합니다. 또는 TraceQL로 검색합니다.
  ```
  { resource.service.name = "order-service" }
  { resource.service.name = "order-service" && name = "inventory.reserve" }
  ```
- **Loki** (agent 모드 로그): `{service_name="order-service"}`. Grafana 데이터소스에 traceId 링크를 설정해 두었지만, 로그에서 trace로 바로 이동되는지는 아직 확인하지 않았습니다.
- **Prometheus**: `http_server_request_duration_seconds_count` 등

### 7.4 API로 확인 (스크립트용)
```bash
curl -s localhost:3200/api/traces/<traceId>                                   # trace 전체
curl -s "localhost:3200/api/search?tags=service.name%3Dorder-service&limit=5"  # 최근 trace 목록
```

---

## 8. 판정 원칙과 자주 헷갈리는 점

| 현상 | 실제 의미 | 판정 방법 |
|---|---|---|
| 로그나 span에 traceId가 있음 | 전파됐다는 뜻이 **아님**. 끊긴 곳에서 새 trace가 시작돼도 traceId는 생김 | 요청 traceId와 **같은지** 비교 (실험 003) |
| no-op 검사에서 valid span이 나옴 | no-op Tracer는 부모 SpanContext를 그대로 감싸 반환함 | `spanBuilder(...).setNoParent()`로 검사 (실험 001) |
| `(parent 미수신)`, `reaches_inventory: false` | 서비스마다 span export 시점이 달라 분석 창 경계에서 잘림 | 창 안에 온전히 들어온 trace(`complete: true`)로만 판정 (실험 004) |
| Kafka 소비 span이 하나도 없음 | 앞 실행의 consumer가 강제 종료돼 group에 남아 있음. 다음 consumer가 `session.timeout`(45초) 동안 파티션을 못 받음 | 정상 종료 확인 후 1분 기다렸다 재실행 (실험 002) |
| 소비 로그에 예전 key가 섞임 | 처리되지 못한 메시지가 다음 실행에서 소비됨 | 해당 시나리오의 key로만 판정 |
| Tempo에 `/actuator/health` trace가 많음 | 하네스의 health 체크도 trace로 남음 (알려진 노이즈) | `rootTraceName`으로 걸러서 봄 |

---

## 9. 문제 해결

| 증상 | 원인 / 해결 |
|---|---|
| `java`를 찾을 수 없음 / Gradle 실행 실패 | `JAVA_HOME` 미지정. 1.2절 |
| `… jar 없음: ./gradlew bootJar -PotelMode=…` | 해당 모드 jar가 없음 (`clean` 후 등). 안내된 명령으로 빌드 |
| `service on :809x not healthy` | 포트 충돌이나 기동 실패. `build/experiments/logs/<mode>-<service>.log` 확인. 이전 실행이 남아 있으면 `/actuator/shutdown` |
| `'partitions assigned' not found` | Kafka가 안 떠 있거나 앞 consumer가 group에 남아 있음. `docker compose ps`로 확인하고 1분 뒤 재실행 |
| DB 연결 실패 | PostgreSQL 컨테이너 확인. 이전 실험 데이터는 남아 있어도 무방 |
| Collector 경고 `"otlp" alias is deprecated` | 설정을 수정한 경우: exporter 이름은 `otlp_grpc`/`otlp_http`를 씀 |
| `infra/otel-collector/data/*.jsonl`이 너무 큼 | `docker compose -f infra/docker-compose.yml stop otel-collector` → 파일 삭제 → `start` |

---

## 10. 정리

```bash
docker compose -f infra/docker-compose.yml down        # 컨테이너 종료 (Tempo/Loki/Postgres 데이터도 사라짐)
```
`build/experiments/`와 `infra/otel-collector/data/`는 git에 포함되지 않습니다.
