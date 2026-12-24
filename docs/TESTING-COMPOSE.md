# docker compose 테스트 가이드

인프라와 서비스 3개를 **모두 docker compose로** 띄워서 trace, metric, log를 확인하는 방법입니다.
로컬에 JDK가 없어도 Docker만 있으면 됩니다.

> 실험을 재현하고 모드끼리 비교하려면 [`TESTING.md`](TESTING.md)의 실험 하네스를 쓰세요. 하네스는 서비스를 로컬 JVM으로 실행합니다.
> 이 문서의 방법은 "지금 상태로 전체를 띄워서 보는" 용도입니다.

| 용도 | 문서 | 서비스 실행 방식 |
|---|---|---|
| 전체 스택을 띄워서 직접 보기, 데모 | 이 문서 | docker compose (profile `apps`) |
| 실험 재현, 모드별 비교, 설정 하나씩 바꿔 보기 | [`TESTING.md`](TESTING.md) | 로컬 JVM (`scripts/experiment.py`, `bootRun`) |

이 문서의 절차는 2026-12-23에 두 모드(micrometer, agent)로 직접 실행했고, 스모크 테스트 5단계를 모두 통과했습니다 (`--async --scheduled`).

---

## 1. 구성

```mermaid
flowchart LR
    subgraph compose["docker compose (프로젝트 otel-lab)"]
        direction LR
        subgraph apps["profile: apps"]
            order[order-service :8091]
            inventory[inventory-service :8092]
            notification[notification-service :8093]
        end
        order -->|HTTP| inventory
        order -->|kafka:19092| kafka[(Kafka)]
        kafka --> notification
        order & inventory -->|JDBC| pg[(PostgreSQL)]
        order & inventory & notification -->|OTLP otel-collector:4318| col[OTel Collector]
        col --> tempo[Tempo] & prom[Prometheus] & loki[Loki]
        tempo & prom & loki --> grafana[Grafana :3000]
    end
    you([curl / 브라우저]) -->|localhost| order
    you --> grafana
```

- 서비스는 `profiles: ["apps"]`로 묶었습니다. `--profile apps`를 붙이지 않으면 예전처럼 인프라만 뜹니다.
- 서비스 이미지는 하나의 Dockerfile(`docker/app.Dockerfile`)로 만듭니다. 빌드 인자는 두 개입니다.
  - `SERVICE`: 어느 서비스를 빌드할지
  - `OTEL_MODE`: 어느 계측 모드로 빌드할지
- 이미지 안에서 Gradle로 jar를 만들기 때문에 로컬 JDK가 필요 없습니다.

### 로컬 JVM 실행과 다른 점

| 항목 | 로컬 JVM (하네스, bootRun) | compose |
|---|---|---|
| Collector 주소 | `localhost:4318` | `otel-collector:4318` |
| DB 주소 | `localhost:5432` | `postgres:5432` |
| Kafka 주소 | `localhost:9092` | `kafka:19092` (컨테이너 전용 리스너) |
| inventory 주소 | `localhost:8092` | `inventory-service:8092` |
| Kafka observation (실험 002) | 모드마다 다름 (`micrometer-kafka-obs`) | **항상 켬** |
| `@Async` context 전파 (실험 003) | 모드마다 다름 (`micrometer-ctx`) | **항상 켬** |
| 스케줄 작업 (실험 004) | `-Dapp.scheduled.enabled=true` | `APP_SCHEDULED_ENABLED=true` |

- compose에서는 실험 002와 003에서 권장한 전파 설정을 기본으로 켭니다. 그래서 micrometer 모드에서도 Kafka와 `@Async` 구간의 trace가 끊기지 않습니다.
- 주소는 `application.yml`을 고치지 않고 환경 변수로 덮어씁니다(Spring relaxed binding). 덮어쓰는 값은 compose 파일의 `x-app-env`에 모아 두었습니다.
- Kafka는 리스너가 두 개입니다.
  - 호스트용 `localhost:9092`: 하네스와 bootRun이 씁니다.
  - 컨테이너용 `kafka:19092`: compose 서비스가 씁니다.

  그래서 두 실행 방식이 같은 Kafka를 함께 쓸 수 있습니다.

> ⚠️ **compose 서비스와 로컬 JVM 서비스를 동시에 띄우지 마세요.** 둘 다 8091~8093 포트를 씁니다.
> 하네스를 돌리기 전에는 `/deploy-apps stop`이나 아래 6절의 명령으로 서비스 컨테이너를 내립니다.

---

## 2. 빠른 시작

### Claude Code skill
| 명령 | 하는 일 |
|---|---|
| `/deploy-all [micrometer\|agent] [scheduled]` | 인프라 + 서비스 기동 → 스모크 테스트 |
| `/deploy-infra [up\|noise\|down]` | 인프라만 기동 / 노이즈 필터 Collector로 기동 / 전부 내림 |
| `/deploy-apps [micrometer\|agent] [scheduled]` | 서비스만 빌드·기동 → 스모크 테스트 (인프라가 떠 있어야 함) |
| `/deploy-apps stop` | 서비스 컨테이너만 내림 |

skill 정의는 `.claude/skills/deploy-*/SKILL.md`에 있습니다. 배포에는 부작용이 있어서, Claude가 알아서 실행하지 않고 사용자가 명령을 입력할 때만 실행되게 해 두었습니다.

### 직접 실행
```bash
# 인프라 + 서비스 (기본: micrometer 모드)
docker compose -f infra/docker-compose.yml --profile apps up -d --build

# 상태: 서비스 3개가 healthy 가 될 때까지 기다림 (첫 빌드 후 기동까지 1분 안팎)
docker compose -f infra/docker-compose.yml --profile apps ps

# 스모크 테스트
python -I scripts/compose_smoke.py --mode micrometer --async
```
PowerShell에서는 환경 변수를 `$env:OTEL_MODE = "agent"`처럼 먼저 지정한 뒤 같은 명령을 실행합니다.

- **첫 빌드는 오래 걸립니다.** Docker 안에서 Gradle 배포판과 의존성을 받기 때문입니다.
- 두 번째 빌드부터는 BuildKit 캐시(`--mount=type=cache`) 덕분에 빨라집니다.

---

## 3. 계측 모드 전환

`OTEL_MODE` 환경 변수 하나로 바꿉니다. 기본값은 `micrometer`입니다.

```bash
OTEL_MODE=agent docker compose -f infra/docker-compose.yml --profile apps up -d --build
python -I scripts/compose_smoke.py --mode agent --async
```

| `OTEL_MODE` | 이미지 태그 | jar 의존성 | 컨테이너 실행 옵션 |
|---|---|---|---|
| `micrometer` | `otel-lab/<서비스>:micrometer` | Micrometer bridge + OTLP exporter 포함 | `-Dspring.profiles.active=micrometer` |
| `agent` | `otel-lab/<서비스>:agent` | bridge/exporter 제외 | `-javaagent:/agent/opentelmetry-javaagent.jar -Dspring.profiles.active=agent` |

- 모드별로 이미지 태그가 다르기 때문에 두 이미지를 모두 남겨 둘 수 있습니다. 모드를 다시 바꿀 때 이미 만든 이미지는 다시 빌드하지 않습니다.
- `both` 모드(안티패턴 재현용)는 compose에서 지원하지 않습니다. 필요하면 하네스를 쓰세요.
- `JAVA_OPTS` 환경 변수를 컨테이너에 넣으면 JVM 옵션을 더 붙일 수 있습니다. 예: `-Dspring.threads.virtual.enabled=true`. `docker/entrypoint.sh`를 참고하세요.

---

## 4. 스모크 테스트 (`scripts/compose_smoke.py`)

스모크 테스트는 서비스 로그를 보지 않고 **Tempo에 저장된 trace로 판정합니다.** 그래서 두 모드 모두 같은 기준으로 확인할 수 있습니다.

```bash
python -I scripts/compose_smoke.py [--mode micrometer|agent] [--async] [--scheduled] [--timeout 60]
```

| 단계 | 확인 내용 | 통과 기준 |
|---|---|---|
| [1] health | 서비스 3개의 `/actuator/health` | 3분 안에 모두 200 |
| [2] 계측 모드 | `GET /debug/otel`의 `javaAgentAttached` | `--mode`와 일치 |
| [3] 주문 흐름 | `POST /orders` → Tempo에서 해당 trace 조회 | **한 trace 안에** 서비스 3개 + Kafka PRODUCER, CONSUMER span이 모두 있음 |
| [4] `@Async` (`--async`) | `POST /async-probe?kind=spring-async` → 응답의 `requestTraceId` 조회 | 그 trace 안에 `async.work` span이 있음 |
| [5] `@Scheduled` (`--scheduled`) | 최근 order-service trace 검색 | 스케줄 root trace(`task ...` 또는 `StockSyncJob.*`)가 2개 이상이고 traceId가 모두 다름 |

- 모두 통과하면 `결과: PASS`가 출력되고 종료 코드는 0입니다. 하나라도 실패하면 종료 코드는 1입니다.
- [5]를 확인하려면 `APP_SCHEDULED_ENABLED=true`로 띄워야 합니다.

```bash
APP_SCHEDULED_ENABLED=true docker compose -f infra/docker-compose.yml --profile apps up -d
python -I scripts/compose_smoke.py --scheduled
```

### 출력 예 (micrometer)
```
[3] 주문 흐름 trace (HTTP → inventory → Kafka → notification)
  ..  POST /orders → 200 {...}
  ok  주문 trace 4f3c...: 서비스 3개 + Kafka PRODUCER/CONSUMER 가 한 trace
        order-service          SERVER    http post /orders
        order-service          CLIENT    http post
        inventory-service      SERVER    http post /inventory/{productId}/reserve
        order-service          PRODUCER  order-placed send
        notification-service   CONSUMER  order-placed receive
        ...
```
span 이름은 모드마다 다릅니다. 예를 들어 Kafka span은 micrometer 모드에서 `send`/`receive`, agent 모드에서 `publish`/`process`입니다. 그래서 스모크 테스트는 이름이 아니라 **span 종류(kind)와 서비스**로 판정합니다.

---

## 5. 직접 확인하기

### 요청 보내기
```bash
curl -X POST "localhost:8091/orders?client=builder&manual=observation" \
  -H 'Content-Type: application/json' -d '{"productId":1,"quantity":1}'
curl -X POST "localhost:8091/async-probe?kind=spring-async"
curl localhost:8091/debug/otel
```

### Grafana (http://localhost:3000)
| 보고 싶은 것 | 위치 | 쿼리 |
|---|---|---|
| 주문 trace | Explore → Tempo → TraceQL | `{ resource.service.name = "order-service" && name =~ ".*orders.*" }` |
| Kafka 구간 | 같음 | `{ kind = producer } >> { kind = consumer }` |
| 서비스별 메트릭 | Explore → Prometheus | `http_server_requests_seconds_count` (micrometer) / `http_server_request_duration_seconds_count` (agent) |
| 로그 | Explore → Loki | `{service_name="order-service"}` (**agent 모드만**, 아래 참고) |

### 로그와 traceId
| 모드 | 컨테이너 로그(`docker compose logs`) | Loki |
|---|---|---|
| micrometer | `[traceId-spanId]`가 찍힘 | 없음 (OTLP 로그 export를 하지 않음) |
| agent | traceId가 찍히지 않음 | 레코드마다 traceId가 들어 있음 |

```bash
docker compose -f infra/docker-compose.yml logs -f order-service
docker compose -f infra/docker-compose.yml logs notification-service | grep -i traceparent
```

---

## 6. 운영 명령

```bash
# 서비스 하나만 다시 빌드해서 교체
docker compose -f infra/docker-compose.yml --profile apps up -d --build order-service

# 서비스만 내리기 (인프라 유지, 하네스를 돌리기 전에 필요)
docker compose -f infra/docker-compose.yml --profile apps rm -sf order-service inventory-service notification-service

# 전부 내리기 (볼륨이 없어서 trace, 로그, DB 데이터가 모두 사라짐)
docker compose -f infra/docker-compose.yml --profile apps down
```

- 서비스만 내릴 때 `stop` 대신 `rm -sf`를 쓰는 이유는 포트를 확실히 비우기 위해서입니다.
- 종료할 때 Kafka consumer group 문제(TESTING.md 참고)는 생기지 않습니다. `docker stop`은 SIGTERM을 보내고, Spring이 정상 종료하면서 consumer가 group을 떠나기 때문입니다.

### 노이즈 필터 Collector와 함께 (실험 005)
```bash
OTELCOL_CONFIG=config-noise.yaml docker compose -f infra/docker-compose.yml --profile apps up -d
# ... 확인 후 기본 설정으로 복구
docker compose -f infra/docker-compose.yml up -d otel-collector
```

---

## 7. 문제 해결

| 증상 | 원인 / 확인 |
|---|---|
| `port is already allocated` (8091~8093) | 로컬 JVM 서비스(하네스, bootRun)가 떠 있음. 그 프로세스를 끄고 다시 실행 |
| 서비스가 `restarting` 반복 | `docker compose -f infra/docker-compose.yml logs <서비스> --tail 100`. 대개 DB나 Kafka 연결 실패. `postgres`/`kafka`가 healthy인지 확인 |
| 스모크 [3]에서 CONSUMER가 없음 | notification-service가 파티션을 받기 전에 요청이 들어감. 몇 초 뒤 다시 실행. 계속 없으면 notification 로그에서 `partitions assigned` 확인 |
| 스모크 [2] 모드 불일치 | 이전 모드의 컨테이너가 남아 있음. `OTEL_MODE`를 지정해 `up -d --build`를 다시 실행 |
| 하네스 실행 시 Kafka 연결은 되는데 이상함 | compose 서비스가 같은 consumer group으로 붙어 있을 수 있음. 서비스 컨테이너를 내린 뒤 하네스를 실행 |
| 첫 빌드가 너무 느림 | 정상. Gradle 배포판과 의존성 다운로드. 이후 빌드는 캐시 사용 |
| agent 컨테이너가 `Error opening zip file or JAR manifest missing : /agent/opentelmetry-javaagent.jar`로 종료 | 이미지 빌드 안에서 Gradle `downloadAgent`(Copy 태스크)로 만든 jar가 `ls`에는 보이지만 열리지 않는 현상이 있었다 (Docker Desktop 29.7 / WSL2 커널 6.18에서 확인, 원인 미확인). 그래서 Dockerfile은 `printAgentPath`로 Gradle 캐시 원본 경로를 받아 `cp`로 복사한다. 확인: `docker run --rm --entrypoint sh otel-lab/order-service:agent -c 'wc -c < /agent/opentelmetry-javaagent.jar'` |
| agent 모드 order-service가 `ClassNotFoundException: io.micrometer.context.ContextSnapshotFactory`로 종료 | agent 모드 jar에는 `context-propagation` 라이브러리가 없다. `AsyncConfig`의 decorator는 이 클래스가 있을 때만 등록되도록 `@ConditionalOnClass`가 붙어 있다. 이 조건을 지우면 다시 생긴다 |
