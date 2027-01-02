# CLAUDE.md

Spring Boot 애플리케이션에서 OpenTelemetry(OTel)가 **어떻게 동작하는지 검증**하고, 실무에 적용할 **관측성(Observability) 설계 원칙을 도출**하기 위한 실험용 프로젝트입니다.
운영 서비스가 아니므로 기능 완성도보다 **"이 설정/코드에서 trace·metric·log가 실제로 어떻게 나오는가"를 재현 가능하게 확인하는 것**이 목적입니다.

> 현재 상태: order/inventory/notification 서비스 + HTTP·JPA·Kafka 경로 + 관측 인프라 구현. 실험 001(계측 모드 비교), 002(Kafka 전파), 003(@Async/가상 스레드), 004(@Scheduled), 005(노이즈 줄이기), 008(Loki와 Elastic 비교), 009(eBPF 서버 감시), 010(SSH 접속 추적), 011(SSH 알림), 012(Elastic 룰로 탐지해서 윗단에 넘기기), 013(빠진 탐지 룰 채우기), 014(알림을 차단, 확인, 기록으로 나누기), 015(웹 공격자의 IP 찾기), 016(요청과 셸을 앱 안에서 잇기), 017(VM, 컨테이너, k8s 어디서든 잇기), 018(HTTP, Kafka, syslog로 윗단에 보내기), 019(HTTPS와 Kafka 인증이 실패할 때), 020(윗단에서 실제로 IP 막기) 완료. ✅ 표시는 실험으로 검증된 내용, 그 외는 설계 의도다.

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
    client([curl / k6]) -->|HTTP| order[order-service :8091]
    order -->|HTTP RestClient| inventory[inventory-service :8092]
    order -->|JPA| pg[(PostgreSQL)]
    inventory -->|JPA| pg
    order -->|Kafka: order-created| kafka[(Kafka)]
    kafka --> notification["notification-service :8093"]
    order -->|"@Async / @Scheduled / 가상 스레드 (실험 003·004)"| order

    order & inventory & notification -->|OTLP gRPC 4317 / HTTP 4318| collector[OTel Collector]
    collector --> tempo[Tempo]
    collector --> prom[Prometheus]
    collector --> loki[Loki]
    tempo & prom & loki --> grafana[Grafana :3000]
```

### 모듈 구조

```
opentelmetry/
├── CLAUDE.md
├── settings.gradle.kts
├── build.gradle.kts              # 공통 플러그인/버전 관리
├── gradle/libs.versions.toml     # 버전 카탈로그 (OTel, Micrometer 버전은 여기서만 관리)
├── common/                       # /debug/otel 진단 엔드포인트, agent 모드용 OpenTelemetry 빈
├── order-service/                # 진입점: HTTP → inventory 호출, DB 저장, Kafka 발행, async/ (실험 003), scheduled/ (실험 004)
├── inventory-service/            # 재고 조회/차감 HTTP API, DB
├── notification-service/         # Kafka 소비 (order-placed)
├── agent-extension/              # 실험 016, 017: 요청이 띄운 프로세스를 기록하는 Java Agent 확장 (agent 모드 전용)
├── vulnerable-web/               # 실험 017: 컨테이너와 k8s 에 올리는, 일부러 취약하게 만든 Spring Boot 앱. 실험용 VM 밖에서 띄우지 않는다
├── infra/
│   ├── docker-compose.yml
│   ├── otel-collector/config.yaml
│   ├── tempo/ prometheus/ loki/ grafana/   # 각 백엔드 설정 + Grafana provisioning
│   ├── ebpf/                     # 실험 009~011: Tetragon, 정책, VM 이미지, 알림 수신기
│   ├── elastic/                  # 실험 008, 012~020: Elasticsearch, Kibana, 탐지 룰과 대응 구분(rules.toml), 전달 프로그램과 차단 서버(forwarder/), 서버에 까는 차단 프로그램(block-agent/), 막으면 안 되는 IP 목록(never-block/, 실제 IP 는 git 제외), 일부러 취약하게 만든 웹 앱(webapp/)과 그 앞의 nginx(proxy/), 앱의 기록을 받는 Collector(otel/), Docker 와 k8s 배포 파일(containers/) (비밀번호는 .env 에 자동 생성, git 제외)
│   ├── otel-collector/data/      # file exporter 출력 (traces/metrics/logs.jsonl, git 제외)
│   └── agent/                    # opentelemetry-javaagent.jar 다운로드 위치 (git 제외)
├── docker/                       # 서비스 공용 Dockerfile, entrypoint (OTEL_MODE 로 모드 전환)
├── .claude/skills/deploy-*/      # 배포 skill: /deploy-infra, /deploy-apps, /deploy-all
├── scripts/experiment.py         # 모드별 실험 하네스 (서비스 기동 → 요청 → span 트리/체크 출력)
├── scripts/compose_smoke.py      # compose 전체 스택 스모크 테스트 (Tempo 에서 trace 판정)
├── scripts/ebpf_lab.py           # 실험 009~011: eBPF 이벤트, SSH 접속 로그, 알림 검증 (컨테이너, KVM VM)
├── scripts/elastic_lab.py        # 실험 008: 같은 VM 에 Elastic Agent 를 붙여 탐지 결과 비교
├── scripts/elastic_forward.py    # 실험 012~014: 룰 적용, 공격, 장애 시험. 윗단까지 도착한 시간과 빠진 알림 확인
├── scripts/web_attacker.py       # 실험 015: 고객 요청 사이에서 웹 공격자의 IP 를 찾는지 확인
├── scripts/request_shell.py      # 실험 016: 앱에 Agent 확장을 붙여서 요청과 셸을 정확히 잇는지 확인
├── scripts/container_lab.py      # 실험 017: 같은 공격을 VM, Docker, k8s 에 보내서 똑같이 잇는지 확인
├── scripts/delivery_lab.py       # 실험 018: 같은 알림을 HTTP, Kafka, syslog 로 보내고 빠지거나 깨지는지 확인
├── scripts/delivery_auth.py      # 실험 019: 토큰, 인증서, 비밀번호, 권한을 깨뜨려도 알림이 남아 있는지 확인
├── scripts/block_lab.py          # 실험 020: 공격자의 IP 를 실제로 막고, 풀고, 되돌리는지 확인. 사람이 막고 푸는 명령도 있다
└── docs/
    └── experiments/              # 실험별 결과 기록 (아래 6절 참고)
```

각 서비스 내부는 **단순 레이어드** 구조를 따른다: `controller` / `service` / `repository` / `domain` / `config`.
관측 관련 설정은 `config/observability` 패키지에 모은다.

---

## 3. 계측 모드 (가장 중요한 설계 규칙)

세 가지 방식을 비교하는 것이 이 프로젝트의 핵심이다. 모드는 Gradle 속성으로 고르며, **의존성 자체가 바뀐다** (루트 `build.gradle.kts`).

✅ **Java Agent와 Micrometer bridge를 함께 쓰면 안 된다** (실험 001). 같은 trace 안에 SERVER/CLIENT span이 중복되고, SDK 두 개가 공존해 resource가 둘로 갈라진다. 또 Agent가 Micrometer OTLP 메트릭 export 요청까지 계측해서 주인 없는 trace가 주기적으로 생긴다. `both` 모드는 이 문제를 재현하는 용도로만 쓴다.

| 모드 | 실행 방법 (목표) | Trace 생성 주체 | 비고 |
|---|---|---|---|
| `micrometer` (기본) | `-PotelMode=micrometer` | Spring Boot Observation API | Agent 미부착. Boot가 `OpenTelemetrySdk` 빈 구성. Global은 no-op ✅ |
| `micrometer` + JDBC | `-PjdbcObservation=true` | 위 + datasource-micrometer | JDBC span 추가 (`query`, `connection` 등 일반 이름) ✅ |
| `agent` | `-PotelMode=agent` | Java Agent (bytecode 계측) | bridge/exporter/registry-otlp 제외 → Boot SDK 빈 미생성 ✅. `OpenTelemetry` 빈 = Global(Agent) |
| `both` | `-PotelMode=both` | 둘 다 | ❌ 안티패턴 재현 전용 |

Spring 프로파일은 모드 이름과 같게 활성화된다 (`spring.profiles.active=<mode>`).

### 수동 계측 규칙
- SDK·exporter 클래스를 비즈니스 코드에서 직접 import하지 않는다.
- ✅ **수동 계측 API는 모드에 따라 정한다. "OTel API 하나로 통일"은 성립하지 않는다** (실험 001).
  - `micrometer` 모드에서 OTel API로 만든 span을 `makeCurrent()`해도, 그 아래에서 일어나는 Observation 기반 호출(RestClient, JDBC 등)의 부모가 되지 못하고 **형제 span**으로 붙는다. 계측된 호출을 감싸야 한다면 **`Observation` API**를 쓴다. OTel API span은 자식이 없는 단독 작업에만 쓴다.
  - `agent` 모드에서는 OTel API span이 정상적으로 부모가 된다. 반대로 `Observation`은 span을 만들지 않고 메트릭만 남긴다.
- `GlobalOpenTelemetry.get()`을 코드 곳곳에서 호출하지 않는다. `OpenTelemetry` 빈을 주입받는다.
  - `micrometer` 모드: Boot의 `OpenTelemetrySdk` 빈을 쓴다. Global은 no-op이다 ✅.
  - `agent` 모드: `common`의 `AgentOpenTelemetryConfig`(`@Profile("agent")`)가 Global을 빈으로 노출한다. `@ConditionalOnMissingBean`을 쓰면 안 된다. 사용자 설정이 auto-configuration보다 먼저 평가되어 micrometer 모드에서 Boot SDK 빈이 밀려나기 때문이다.
- no-op 여부를 확인할 때는 `spanBuilder(...).setNoParent()`로 검사한다. no-op Tracer는 부모 SpanContext를 그대로 감싸서 돌려주기 때문에, 요청 처리 중에 검사하면 no-op이어도 valid로 나온다 ✅.
- `Span`을 시작하면 반드시 `try (Scope scope = span.makeCurrent()) { ... } finally { span.end(); }` 형태로 종료한다. 예외는 `span.recordException(e)` + `span.setStatus(StatusCode.ERROR)`.
- Span 이름은 저카디널리티(`inventory.reserve`), 가변 값은 attribute로(`order.id`). 사용자 ID 등 고카디널리티 값을 metric label로 쓰지 않는다.
- 커스텀 attribute 키는 `app.` 접두사를 붙이고, 표준이 있으면 OTel Semantic Conventions를 따른다.
- ✅ 빠지면 안 되는 보안 기록은 span이 아니라 **로그**로 남긴다. 외부에서 온 `traceparent`의 샘플링 값 때문에 span이 사라진다 (실험 016).
- ✅ Context에 넣은 요청 정보는 요청이 끝난 뒤에도 스레드에 남을 수 있다. 오래 도는 작업을 요청 처리 중에 시작하면 다른 요청의 정보가 붙는다 (실험 016).
- ✅ 앱이 띄운 프로세스를 바깥의 기록과 이을 때는 pid를 쓰지 않는다. 컨테이너 안과 밖의 pid가 다르다. 환경 변수로 일회용 번호를 넘긴다 (실험 017).

---

## 4. 검증 대상 전파 경로

각 경로에 대해 **세 모드에서 trace가 끊기지 않는지**를 확인하는 것이 실험 단위다.

| 경로 | 확인 포인트 |
|---|---|
| 동기 HTTP | ✅ `RestClient`는 Spring이 주입한 `RestClient.Builder`로 만들어야 한다. micrometer 모드에서 `RestClient.create()`를 쓰면 trace가 둘로 끊긴다. agent 모드에서는 JDK HttpClient 자체가 계측되므로 둘 다 전파된다 |
| Kafka | ✅ 전파 수단은 레코드 헤더의 `traceparent`다. **micrometer 모드는 기본으로 끊긴다.** `spring.kafka.template.observation-enabled=true`와 `spring.kafka.listener.observation-enabled=true`를 둘 다 켜야 CONSUMER가 PRODUCER의 자식이 된다. agent 모드는 설정 없이 이어진다. span 이름이 모드마다 다르다(`send`/`receive` vs `publish`/`process`) (실험 002) |
| DB (JPA/JDBC) | ✅ agent 모드는 spring-data → hibernate → jdbc 계층의 span이 의미 있는 이름(`SELECT otel.product`)으로 자동 생성된다. micrometer 모드는 기본으로 0개이고, `datasource-micrometer`를 넣으면 `query`/`connection` 같은 일반 이름으로 생성된다 |
| `@Async` | ✅ micrometer 모드는 `ContextPropagatingTaskDecorator` **빈을 등록해야** 전파된다. 빈이 하나면 Boot가 `applicationTaskExecutor`에 자동 적용한다. agent 모드는 설정 없이 전파된다 (실험 003) |
| 가상 스레드 | ✅ 가상 스레드 여부는 결과를 바꾸지 않는다. decorator 유무(micrometer)와 실행기 종류가 결정한다. `Thread.ofVirtual().start()`는 **agent도 전파하지 않는다**. Spring 밖 실행기(`Executors.new*`, executor를 생략한 `CompletableFuture.runAsync`)는 micrometer 모드에서 끊긴다. 비동기 실행은 주입받은 `TaskExecutor`로만 한다 (실험 003) |
| `@Scheduled` | ✅ 두 모드 모두 설정 없이 실행마다 새 root trace(INTERNAL)를 만든다. 스레드를 재사용해도 context가 남지 않는다. span 이름이 모드마다 다르다(`task stock-sync-job.sync-stock` vs `StockSyncJob.syncStock`). 주기가 짧으면 trace 양이 많아진다 (실험 004). 스케줄 작업은 `app.scheduled.enabled=true`일 때만 켜진다 |
| Baggage | `management.tracing.baggage.remote-fields`, MDC 연동(`correlation-fields`)으로 로그에 값이 실리는지 |

노이즈 처리 ✅ (실험 005):
- health check나 주기 작업처럼 노이즈가 되는 trace는 **Collector `tail_sampling` drop 정책으로 trace 통째로** 거른다 (`infra/otel-collector/config-noise.yaml`). 두 모드 모두에서 업무 trace와 메트릭을 건드리지 않았다.
- root 계측만 끄면 안 된다. micrometer의 `observations.enable`이나 agent의 `spring-scheduling.enabled=false`를 쓰면 하위 span이 고아 root로 흩어진다. micrometer는 메트릭까지 같이 사라진다.
- micrometer 모드에서 이름 기반 Sampler는 쓸 수 없다. Observation span은 이름과 attribute 없이 시작되기 때문이다.

로그 상관관계 ✅: micrometer 모드는 Boot 기본 correlation 패턴으로 콘솔에 `[traceId-spanId]`가 찍힌다. OTLP 로그 export는 하지 않는다.
agent 모드는 콘솔에 traceId가 **찍히지 않는다**. 대신 Agent가 로그를 OTLP로 내보내고, 각 레코드에 traceId가 들어 있어 Loki에서 trace와 연결된다. Agent가 쓰는 MDC 키는 `trace_id`/`span_id`다(미검증).

---

## 5. 개발 명령어

실험별 재현 방법, 판정 기준, 수동 테스트 방법은 **`docs/TESTING.md`**에 정리했다.
서비스까지 docker compose로 띄우는 방법은 **`docs/TESTING-COMPOSE.md`**에 있다.
eBPF 서버 감시(실험 009~011)를 VM에 직접 접속해서 테스트하는 방법은 **`docs/TESTING-EBPF.md`**에 있다.

- 실행 방식은 두 가지다.
  - **로컬 JVM**: 하네스, bootRun. 실험과 모드 비교에 쓴다.
  - **compose**: `--profile apps`, `OTEL_MODE=micrometer|agent`. 전체 스택을 띄워서 볼 때 쓴다.
- 두 방식은 같은 포트(8091~8093)를 쓰므로 동시에 띄우지 않는다.
- compose 서비스는 Kafka observation과 `@Async` 전파(실험 002, 003)를 항상 켠 상태로 뜬다.
- 서비스 실행 설정은 네 곳에 나뉘어 있다: `bootRun`, `scripts/experiment.py`, compose `x-app-env`, `docker/entrypoint.sh`. 하나를 바꾸면 나머지도 함께 맞춘다.

```bash
# 인프라 기동 (Collector, Tempo, Prometheus, Loki, Grafana, Kafka, PostgreSQL)
docker compose -f infra/docker-compose.yml up -d

# 빌드 / 테스트
./gradlew build
./gradlew test
./gradlew :order-service:test --tests "*OrderTraceTest"

# 서비스 실행 (모드 선택, agent 계열은 downloadAgent 자동 수행)
./gradlew :inventory-service:bootRun -PotelMode=micrometer
./gradlew :order-service:bootRun -PotelMode=micrometer

# 요청 발생 (client=builder|raw, manual=otel|observation)
curl -X POST "localhost:8091/orders?client=builder&manual=otel" -H 'Content-Type: application/json' -d '{"productId":1,"quantity":2}'
curl localhost:8091/debug/otel     # OpenTelemetry 빈/Global/Agent 부착 여부 진단

# 모드별 비교 실험 (jar 기반, 결과는 build/experiments/)
./gradlew bootJar -PotelMode=micrometer && ./gradlew bootJar -PotelMode=agent && ./gradlew downloadAgent
python -I scripts/experiment.py micrometer agent                       # 001: HTTP/JPA
python -I scripts/experiment.py micrometer micrometer-kafka-obs agent --tag 002 --scenarios "client=builder&manual=observation"   # 002: Kafka
# 003(@Async), 004(@Scheduled) 실행 명령은 scripts/experiment.py 상단 docstring 참고
```

- Grafana: http://localhost:3000 (Explore → Tempo에서 traceId 검색)
- Collector 디버깅: `infra/otel-collector/data/*.jsonl`(file exporter 원본)이나 `debug` exporter 로그로 확인한다.
- Collector 0.16x 기준 이름: `otlp_grpc`/`otlp_http` exporter를 쓴다(`otlp`/`otlphttp`는 deprecated). batch processor도 deprecated라 쓰지 않는다.
- Windows: PATH에 `java`가 없다. Gradle은 `JAVA_HOME`을 Gradle이 받아 둔 JDK 21(`~/.gradle/jdks/eclipse_adoptium-21-*`)로 지정하고 실행한다. 툴체인도 같은 JDK를 자동으로 찾는다.
- 실험 하네스는 서비스를 `/actuator/shutdown`으로 정상 종료한다. 강제 종료하면 Kafka consumer가 group을 떠나지 못해, 다음 실행이 45초 동안 파티션을 받지 못한다. 서비스를 직접 띄웠다면 Ctrl+C로 끈다.
- 로컬 8081 포트는 다른 프로세스가 쓰고 있어서 서비스 포트를 8091/8092/8093으로 정했다.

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
agent 모드는 `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT` 등 **환경 변수**로 설정한다. `bootRun` 태스크와 `scripts/experiment.py`가 같은 값을 주입한다. 두 곳을 같이 고쳐야 한다.

---

## 6. 실험 기록 규칙

이 프로젝트의 산출물은 코드보다 **검증된 결론**이다.

- 실험 1건 = `docs/experiments/NNN-주제.md` 1개 (예: `001-instrumentation-modes.md`)
- 형식: **가설 → 설정(모드/의존성/프로퍼티) → 재현 절차 → 결과(Grafana 캡처 또는 span 트리) → 결론/설계 원칙**
- 결과가 예상과 다르면 그 원인(어떤 auto-configuration, 어떤 instrumentation이 동작/미동작했는지)까지 적는다.
- 추측으로 결론을 쓰지 않는다. 실제 실행으로 확인되지 않은 내용은 "미검증"으로 표시한다.

---

## 7. 테스트 규칙

- 계측 검증 테스트는 `opentelemetry-sdk-testing`의 `InMemorySpanExporter` / `OpenTelemetryExtension`으로 span을 수집해 **span 이름, parent-child 관계, attribute**를 assert한다.
- 통합 테스트(Kafka, PostgreSQL)는 Testcontainers를 사용한다.
- ✅ 비동기 경계의 전파는 traceId가 **같은지**로 검증한다. "로그나 span에 traceId가 있다"는 근거가 되지 못한다. context를 잃어도 새 root trace가 생겨서 MDC가 채워지기 때문이다 (실험 003).
- "trace가 이어진다"는 같은 `traceId` + 올바른 `parentSpanId`로 검증한다. 로그 출력만으로 판단하지 않는다.

---

## 8. 의존성·버전 관리

- 모든 버전은 `gradle/libs.versions.toml`에서만 관리한다.
- Micrometer / OTel SDK 버전은 Spring Boot BOM이 관리하는 버전을 우선 사용하고, 임의로 override하지 않는다. override가 필요하면 이유를 주석으로 남긴다.
- OTel Java Agent jar는 저장소에 커밋하지 않는다. `./gradlew downloadAgent`로 `infra/agent/`에 받고, 버전은 카탈로그에서 관리한다.
- `datasource-micrometer`는 1.x를 쓴다. 1.x가 Boot 3.x용이고 2.x는 Boot 4.x용이다.
- 2026-12 기준 Maven Central 최신은 Boot 4.2.x이고, 3.5 라인의 최신 패치는 3.5.16이다. 3.5의 OSS 지원 기간은 spring.io에서 다시 확인해야 한다(미확인). Boot 4.x로 올리는 것은 별도 실험으로 다룬다.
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
