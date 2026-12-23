# 003. 스레드 경계(@Async, 가상 스레드)에서의 context 전파

- 실행일: 2026-12-23
- 환경: Spring Boot 3.5.16 / Spring Framework 6.2.19 / Micrometer context-propagation 1.1.4 / Java 21 / OTel Java Agent 2.34.0
- 재현: `./gradlew bootJar -PotelMode=micrometer && ./gradlew bootJar -PotelMode=agent` →
  `python -I scripts/experiment.py micrometer micrometer-ctx micrometer-vt micrometer-vt-ctx agent agent-vt --tag 003 --scenarios "/async-probe?kind=spring-async" "/async-probe?kind=virtual-thread" "/async-probe?kind=vt-executor" "/async-probe?kind=completable-future"`
- 원본 출력: `build/experiments/003-<mode>.json` (git 제외)

## 시나리오

order-service `POST /async-probe?kind=<kind>` (HTTP SERVER span 안에서 실행) → 비동기 작업 1건을 띄우고 바로 응답한다.
비동기 작업은 OTel API로 leaf span `async.work`를 만들고(실험 001 원칙: 자식 없는 span은 OTel API로 만들어도 됨), 스레드 이름·가상 스레드 여부·`Span.current()` traceId를 로그와 span attribute로 남긴다.

| kind | 실행 방식 |
|---|---|
| `spring-async` | `@Async` 메서드 (Boot 자동 구성 `applicationTaskExecutor`) |
| `virtual-thread` | `Thread.ofVirtual().start(...)` 직접 생성 |
| `vt-executor` | `Executors.newVirtualThreadPerTaskExecutor()` 직접 생성 |
| `completable-future` | `CompletableFuture.runAsync(...)` (ForkJoinPool common pool) |

| 모드 | 설정 |
|---|---|
| `micrometer` | 플랫폼 스레드, TaskDecorator 없음 |
| `micrometer-ctx` | + `ContextPropagatingTaskDecorator` 빈 (`app.async.context-propagation=true`) |
| `micrometer-vt` | + `spring.threads.virtual.enabled=true` (decorator 없음) |
| `micrometer-vt-ctx` | 가상 스레드 + decorator |
| `agent` | Java Agent, 플랫폼 스레드 |
| `agent-vt` | Java Agent + `spring.threads.virtual.enabled=true` |

## 가설

| # | 가설 |
|---|---|
| A1 | `micrometer`에서 `@Async` 작업은 context를 잃는다. `async.work`가 새 root trace로 생기고 로그 MDC traceId가 비어 있다 |
| A2 | `ContextPropagatingTaskDecorator` 빈을 등록하면 Boot가 `applicationTaskExecutor`에 적용해서 `@Async` 작업이 SERVER span의 자식이 된다 |
| A3 | 가상 스레드(`spring.threads.virtual.enabled=true`)를 켜도 결과는 A1/A2와 같다. 스레드 종류가 아니라 decorator 유무가 결정한다 |
| A4 | Spring이 관리하지 않는 실행기(`Thread.ofVirtual()`, `newVirtualThreadPerTaskExecutor`, `CompletableFuture`)는 decorator와 상관없이 micrometer 모드에서 전부 context를 잃는다 |
| A5 | `agent`는 `java.util.concurrent` 계측 덕분에 `@Async`, `CompletableFuture`, `newVirtualThreadPerTaskExecutor` 모두 전파한다. `Thread.ofVirtual().start()`는 Executor가 아니므로 전파 여부가 불확실하다 |

## 결과

`async.work` span이 요청 SERVER span의 자식이 되었는지 본 결과다. ✅는 전파됨, ❌는 새 root trace로 분리됨.

| kind \ 모드 | micrometer | micrometer-ctx | micrometer-vt | micrometer-vt-ctx | agent | agent-vt |
|---|---|---|---|---|---|---|
| `spring-async` (`@Async`) | ❌ | ✅ | ❌ | ✅ | ✅ | ✅ |
| `virtual-thread` (`Thread.ofVirtual().start`) | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |
| `vt-executor` (`newVirtualThreadPerTaskExecutor`) | ❌ | ❌ | ❌ | ❌ | ✅ | ✅ |
| `completable-future` (common pool) | ❌ | ❌ | ❌ | ❌ | ✅ | ✅ |

- 실행 스레드: `spring-async`는 `task-1`이다. `-vt` 모드에서는 `virtual=true`로, Boot가 `applicationTaskExecutor`를 가상 스레드 기반 `SimpleAsyncTaskExecutor`로 바꾼다. `vt-executor`의 가상 스레드는 이름이 비어 있다.
- 판정 근거 두 가지가 모든 칸에서 일치했다. 하나는 span의 parent이고, 다른 하나는 작업 시작 시점의 `Span.current()` traceId(`app.inherited.trace_id`)다.

### 측정 함정: 로그에 traceId가 있다고 전파된 것이 아니다
context를 잃은 경우(❌)에도 micrometer 모드 로그에는 traceId가 찍혔다.
```
[task-1] [008e3295…-ca1da734…] async work kind=spring-async ... inheritedTraceId=00000000000000000000000000000000
```
이 traceId는 요청의 trace가 아니다. `async.work`가 **새로 만든 root trace**의 ID다. Boot의 MDC 연동은 Observation뿐 아니라 OTel API의 `makeCurrent()`에도 반응한다. 그래서 끊긴 trace에서도 MDC가 채워진다. 이 동작은 로그로만 관찰했고, Boot 소스는 확인하지 않았다.
→ 전파 여부는 **요청 traceId와 같은지**로 판정해야 한다. "로그에 traceId가 있다"로 판정하면 안 된다.

agent 모드는 실험 001과 같이 콘솔 로그에 traceId가 찍히지 않는다.

## 가설 판정

| # | 판정 | 근거 |
|---|---|---|
| A1 | ✅ 맞음 (일부 수정) | context를 잃고 새 root trace가 생긴다. 단 "MDC traceId가 비어 있다"는 틀렸다. 새 root trace의 ID로 채워진다 (위 측정 함정) |
| A2 | ✅ 맞음 | `ContextPropagatingTaskDecorator` 빈 하나만 등록하면 Boot가 `applicationTaskExecutor`에 자동 적용한다. 별도 executor 설정이 필요 없다 |
| A3 | ✅ 맞음 | 가상 스레드 여부와 상관없이 decorator 유무만 결과를 바꾼다 (`micrometer-vt`=❌, `micrometer-vt-ctx`=✅) |
| A4 | ✅ 맞음 | Spring 밖 실행기 3종은 micrometer 모드에서 decorator가 있어도 전부 ❌ |
| A5 | ✅ 맞음 + 불확실했던 부분 확정 | Agent는 `@Async`, `newVirtualThreadPerTaskExecutor`, `CompletableFuture`를 전파한다. **`Thread.ofVirtual().start()`는 Agent도 전파하지 않는다** |

## 결론 / 설계 원칙

1. **micrometer 모드: `ContextPropagatingTaskDecorator` 빈을 기본으로 등록한다.** 이 빈이 없으면 `@Async`는 조용히 trace를 끊는다. 가상 스레드를 켜도 똑같이 필요하다.
2. **Spring이 관리하지 않는 실행기를 직접 만들지 않는다.** `CompletableFuture.runAsync(r)`처럼 executor를 생략하는 호출, `Executors.new*()`, `Thread.ofVirtual().start()`가 해당한다. 비동기 실행은 주입받은 `TaskExecutor`나 `AsyncTaskExecutor`로 한다. 이 방식(`@Async`)은 두 모드 모두 전파되는 것을 확인했다. `CompletableFuture`에 그 executor를 넘기는 경우도 전파될 것으로 보지만 아직 검증하지 않았다(다음 실험 후보).
3. 직접 스레드를 만들어야 한다면 context를 직접 넘긴다. OTel API라면 `Context.current().wrap(runnable)`, Micrometer라면 `ContextSnapshotFactory`를 쓴다. 이 방법은 아직 검증하지 않았다(다음 실험 후보).
4. **Agent도 만능이 아니다.** Executor는 계측하지만 `Thread.start()`로 직접 만든 스레드는 계측하지 않는다. 가상 스레드를 `Thread.ofVirtual()`로 바로 띄우는 코드가 늘수록 이 구멍이 커진다.
5. 비동기 경계의 전파 테스트는 traceId가 **같은지**로 assert한다. traceId가 **있는지**로 assert하면 끊긴 경우도 통과해 버린다.

## 미검증 / 다음 실험 후보
- `Context.current().wrap()`, `ContextSnapshotFactory`로 직접 전파했을 때 두 모드의 결과
- `@Scheduled`: 실행마다 새 root trace가 생기는지, 스케줄러 스레드풀과 가상 스레드에서 차이가 있는지
- `CompletableFuture.runAsync(r, taskExecutor)`처럼 executor를 명시하면 micrometer-ctx에서 전파되는지
- MDC가 OTel API `makeCurrent()`에 반응하는 구조를 Boot 소스로 확인
