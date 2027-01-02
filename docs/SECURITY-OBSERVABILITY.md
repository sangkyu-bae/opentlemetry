# 보안 관측 (Security Observability) 계획

- 작성일: 2026-12-25
- 상태: 실험 008~020 완료. 006은 설계 초안, 007은 시작 전 (3절 표 참고)

실험 001~005에서는 "trace가 이어지는가"를 확인했다. 다음 단계에서는 **같은 OTel 수집 계층으로 보안 이벤트까지 믿고 다룰 수 있는가**를 확인한다.
이 문서는 방향, 실험 후보, 정해야 할 것을 모아 두는 곳이다. 실험 하나를 시작할 때마다 `docs/experiments/NNN-주제.md`로 옮겨서 진행한다.
SSH 접속 추적(실험 009, 010)이 무엇인지는 [`EBPF-SSH-TRACKING.md`](EBPF-SSH-TRACKING.md)에 정리했다.

> 이 저장소는 공개되어 있다. 시나리오는 모두 **가상의 주문 도메인**으로 만들고, 실제 시스템의 구성, 주소, 계정, 사고 내용은 적지 않는다.

---

## 1. 목표 구조

```mermaid
flowchart LR
    subgraph src[발생 지점]
        app["애플리케이션<br/>업무 보안 이벤트"]
        os["OS<br/>SSH 접속, 권한 전환"]
        kernel["커널 (eBPF)<br/>프로세스, 네트워크"]
    end
    app & os & kernel --> collector["OTel Collector<br/>수집, 정제, 분기"]
    collector -->|운영| ops["Tempo / Prometheus / Loki"]
    collector -->|보안| sec["보안 이벤트 저장소<br/>(해킹 탐지는 Elastic)"]
    ops & sec --> view["조회, 탐지, 경보"]
```

위 그림은 처음 세운 목표다. 지금은 이렇게 되어 있다.

| 경로 | 상태 |
|---|---|
| 애플리케이션 → Collector → Tempo, Prometheus, Loki | 있음 (실험 001~005) |
| SSH 로그, eBPF(Tetragon) → Collector → Loki → Grafana | 있음 (실험 009~011) |
| 서버 이벤트 → Elastic Agent → Elasticsearch → 탐지 룰 → 윗단, 차단 서버 | 있음 (실험 008, 012~020). Collector가 아니라 Elastic Agent가 모은다. 웹 앱이 프로세스를 띄운 기록만 Collector로 들어간다 |
| 애플리케이션의 업무 보안 이벤트 | 없음 (실험 006) |

### 왜 자동 계측만으로는 부족한가

| 알고 싶은 것 | 자동 계측 | 필요한 것 |
|---|---|---|
| 어떤 API가 호출됐고 응답 코드가 무엇인가 | 가능 | - |
| 서비스끼리 어떻게 호출했는가 | 가능 (실험 001, 002) | - |
| **남의 주문을 조회하려 했는가** | 불가능. 403이라는 결과만 보인다 | 업무 코드가 직접 남기는 이벤트 |
| 서버에 누가 접속해서 권한을 바꿨는가 | 불가능 | OS 로그 수집 |
| JVM 밖의 프로세스(`curl`, 자식 프로세스)가 어디로 통신했는가 | 불가능 | OS 감사 로그 또는 eBPF |

---

## 2. 원칙 (가설 포함)

| 원칙 | 근거 | 상태 |
|---|---|---|
| 보안 이벤트는 trace 샘플링과 무관하게 전부 남아야 한다 | 샘플링에서 빠진 요청이 문제의 요청일 수 있다 | 실험 006에서 검증 |
| 업무 코드는 계측 모드를 몰라야 한다 | 실험 001에서 수동 계측 API가 모드마다 다르게 동작했다. 이벤트를 span이 아니라 **로그(SLF4J)**로 남기면 모드 차이를 피할 수 있다는 것이 가설이다 | 실험 006에서 검증 |
| 민감정보는 발생 지점에서 뺀다. Collector의 제거 규칙은 두 번째 방어선이다 | Collector에 도착하기 전에 파일이나 콘솔에 이미 남는다 | 설계 원칙 |
| 이벤트에는 고유 ID를 넣는다 | 유실과 중복을 건수로 셀 수 있어야 한다 | 실험 006, 007에서 사용 |

---

## 3. 실험 후보

번호와 순서는 예정이며 바뀔 수 있다.

| 번호 | 질문 | 새로 필요한 것 | 상태 |
|---|---|---|---|
| [006](experiments/006-security-event.md) | trace를 10%만 샘플링해도 보안 이벤트는 100% 남는가? 두 모드에서 필드가 같은가? | 주문 소유자 필드, 조회 API | 설계 초안 |
| 007 | Collector나 저장소가 죽었다 살아나면 몇 건이 유실, 중복되는가? | `file_storage` 설정, 중단 시나리오 | 후보 |
| [008](experiments/008-loki-vs-elastic.md) | 같은 탐지 규칙을 Loki와 Elastic으로 만들면 무엇이 다른가? | Elasticsearch, Kibana, Elastic Agent | 완료 (SSH 시나리오로 비교. 앱 이벤트 비교는 006 이후) |
| [009](experiments/009-ebpf-server-events.md) | 서버에서 일어난 일을 eBPF로 감지해서 화면까지 보낼 수 있는가? Java Agent가 못 보는 것을 볼 수 있는가? | Tetragon, VM | 완료 (OBI 비교는 남음) |
| [010](experiments/010-ssh-session.md) | 어디서 접속한 누가 무엇을 했는지 한 화면에 이을 수 있는가? | 009의 VM, `journald` receiver | 완료 (앱 이벤트와 잇기는 남음) |
| [011](experiments/011-ssh-alert.md) | 여러 번 실패한 IP가 접속에 성공하면 사람이 보지 않아도 알 수 있는가? | Grafana 알림 규칙, webhook 수신기 | 완료 (메신저 연결과 비밀번호 실패 횟수 세기는 남음) |
| [012](experiments/012-realtime-forward.md) | Elastic 룰로 탐지한 것을 윗단까지 빠짐없이, 몇 초 만에 넘길 수 있는가? | 탐지 룰, 전달 프로그램, FIM 연동 | 완료 (실제 윗단 연결은 남음) |
| [013](experiments/013-rule-coverage.md) | 빠져 있던 공격(외부 SSH 시도, 유출, 커널 모듈, 터널, 스캔)도 잡을 수 있는가? 잘못 울리는 룰은? | 기본 룰 7개, 직접 만든 룰 3개 | 완료 |
| [014](experiments/014-rule-actions.md) | 어떤 알림을 자동으로 막아도 되는가? 엉뚱한 IP를 막지 않는가? | 룰별 대응 구분, 차단 제외 대역, 가짜 IP 방지 | 완료 (실제 차단 장비 연결은 남음) |
| [015](experiments/015-web-attacker-ip.md) | 웹 앱을 뚫은 공격자의 IP를 접근 로그에서 찾을 수 있는가? 요청이 몰려도 맞는가? | nginx 접근 로그, 시계 보정 | 완료 (명령이 주소에 없으면 후보만 나온다. 앱 안에서 직접 잇는 방법은 016) |
| [016](experiments/016-request-to-shell.md) | 요청이 몰려도, POST여도 셸을 띄운 요청을 정확히 찾을 수 있는가? 공격자가 피하거나 속일 수 있는가? | Java Agent 확장, 접근 로그와 대조 | 완료 (프로세스를 띄우지 않는 공격은 남음. 컨테이너는 017) |
| [017](experiments/017-container-k8s.md) | 앱이 VM, Docker, k8s 어디서 돌든 같은 방법으로 이어지는가? | 환경 변수로 넘기는 일회용 번호, Docker, k3s | 완료 (여러 노드, Ingress, 컨테이너 탈출은 남음) |
| [018](experiments/018-delivery-formats.md) | 윗단이 HTTP, Kafka, syslog 중 무엇으로 받든 알림이 빠지거나 깨지지 않는가? | 보내는 방법과 형식(JSON, CEF), 받았는지 확인하는 방법 | 완료 (실제 SIEM 제품 연결은 남음) |
| [019](experiments/019-delivery-auth.md) | 윗단의 인증이 실패할 때 알림이 사라지지 않는가? | HTTPS(토큰, 양쪽 인증서), Kafka(SASL_SSL, 권한) | 완료 (실제 윗단 연결은 남음) |
| [020](experiments/020-block-ip.md) | 윗단이 공격자의 IP를 실제로 막고, 잘못 막으면 되돌릴 수 있는가? | 차단 서버, nftables | 완료 (서버 여러 대, 로드밸런서 뒤는 남음) |

### 007. 유실과 중복
- 비교: 메모리 큐(기본) / `file_storage`를 붙인 디스크 큐
- 방법: 이벤트를 계속 보내는 중에 Collector를 강제 종료하고 다시 띄운 뒤, 이벤트 ID로 유실과 중복 건수를 센다.
- 현재 `infra/otel-collector/config.yaml`에는 디스크 큐 설정이 없다.

### 008. Loki와 Elastic 비교
- 단일 조건 규칙: 5분 동안 한 사용자가 서로 다른 타인 주문 3건 이상 조회 시도
- 순서가 있는 규칙: 거부가 발생한 뒤 2분 안에 같은 사용자의 조회 성공
- 두 저장소에 같은 이벤트를 보내고, 규칙 작성 난이도와 탐지 결과를 비교한다.
- Elastic을 추가하면 로컬 Docker 메모리(약 15GiB)를 많이 쓴다. 다른 컨테이너를 내리고 진행해야 할 수 있다.

결과: 앱 이벤트(006)가 아직 없어서 SSH 공격으로 비교했다. 한쪽이 다 잡지 못하고 서로 놓치는 것이 달랐다. Elastic이 더 많이 잡았고 순서도 볼 수 있다. 기본 규칙은 주기가 5분이라 느리지만, 직접 만든 규칙을 10초로 돌리면 Grafana에 뒤지지 않았다. 대신 메모리를 약 4배 쓰고, 무료로는 알림을 밖으로 바로 보내지 못해 API로 읽어 가야 한다. 위의 두 규칙은 006을 마친 뒤 비교할 수 있다.

### 009. eBPF
서버에서 일어난 일이 화면까지 도달하는지를 먼저 확인하고, Java Agent와의 비교는 그다음에 한다.

```mermaid
flowchart LR
    subgraph vm["Docker Desktop의 리눅스 커널 (모든 컨테이너가 공유)"]
        target["target-server<br/>ubuntu + sshd"]
        tetragon["Tetragon<br/>(privileged)"]
        target -.->|"프로세스, 파일, 네트워크 이벤트"| tetragon
    end
    tetragon -->|"JSON 파일 (공유 볼륨)"| collector["OTel Collector<br/>file_log"]
    collector -->|OTLP| loki[(Loki)]
    loki --> grafana[Grafana]
```

| 단계 | target-server에서 하는 일 | 필요한 설정 | 통과 기준 |
|---|---|---|---|
| 1 | `whoami`, `curl` 실행 | 없음 (`process_exec`, `process_exit`는 기본으로 나온다) | 실행한 명령이 Grafana에 보인다 |
| 2 | 외부로 TCP 연결, `/etc/passwd` 수정 | `TracingPolicy` 2개 | 어떤 프로세스가 했는지와 함께 보인다 |
| 3 | SSH로 접속해서 root로 전환 | 없음 | 부모-자식 관계로 `sshd → bash → su`를 따라갈 수 있다 |

결과: 1단계는 통과했다. 2단계의 네트워크는 20건 모두 감지됐지만 실행한 프로세스와 컨테이너가 비어 있어 화면까지 가지 못했다. Docker Desktop과 WSL 배포판은 PID 네임스페이스가 최상위가 아니어서 생기는 문제다. 커널이 따로 있는 VM에서는 1~3단계가 모두 통과했다.

확인한 제약:
- **커널을 공유하므로 다른 컨테이너의 이벤트도 모두 잡힌다.** 명령어 인자에 비밀값이 있을 수 있으므로 처음부터 `--export-allowlist`의 `container_id`로 대상만 내보낸다. 이 필터는 JSON 파일 출력에만 적용된다.
- 컨테이너는 서버를 흉내 낸 것이다. 부팅, systemd, 커널 모듈 같은 실제 서버의 동작은 확인할 수 없다.
- 로컬 커널에는 `CONFIG_BPF_KPROBE_OVERRIDE`가 없고 활성 LSM 기본값에 `bpf`가 없다. 감지에는 필요 없지만, 호출을 막는 `Override`와 LSM 훅은 쓸 수 없을 것으로 본다(미검증).
- Tetragon 공식 문서에는 Windows Docker Desktop(WSL2) 지원 여부가 나와 있지 않다. 1단계에서 확인한 결과, 뜨고 이벤트도 나오지만 프로세스 관계는 믿을 수 없다.

이어서 할 것:
- 앱의 `RestClient` 호출 / 컨테이너 안에서 실행한 `curl` / JVM이 띄운 자식 프로세스의 호출을 놓고, Agent만 쓸 때와 OBI, Tetragon을 더할 때 각각 무엇이 보이는지 비교한다.
- OBI와 Agent를 같이 쓰면 실험 001의 `both` 모드처럼 span이 중복되는지도 본다.

### 010. OS 로그
- `sshd`와 `systemd-logind` 로그를 `journald` receiver로 읽고, 커널의 audit 세션 번호로 eBPF 이벤트와 잇는다. `sudo`, `su`는 eBPF 이벤트로 본다.
- 접속 IP부터 root로 실행한 명령까지 이어진다. `systemd-run`처럼 접속에서 벗어나는 방법은 남아 있다.
- Agent의 traceId와는 이어지지 않는다. 무엇을 기준으로 앱 이벤트와 연결할지(시간, 호스트, 계정)는 아직 확인하지 않았다.

---

## 4. 하고 싶은 것 / 테스트할 것

나온 순서대로 추가하고, 실험으로 옮기면 번호를 연결한다.

| # | 추가일 | 하고 싶은 것 / 확인하고 싶은 것 | 연결된 실험 | 상태 |
|---|---|---|---|---|
| 1 | 2026-12-25 | Docker로 리눅스 서버를 띄우고, 그 안에서 일어나는 일을 eBPF가 감지해서 로그로 넘기고, 적재해서 화면으로 볼 수 있는지 | [009](experiments/009-ebpf-server-events.md) | 됨. VM에서는 SSH 접속부터 root 전환, 네트워크 연결, 파일 변경까지 Grafana에 보임. Docker Desktop에서는 명령 실행만 됨 |
| 2 | 2026-12-28 | 해킹 여부를 실시간으로 탐지해서 윗단으로 넘기기. Elastic Security에 룰을 배치하는 방식으로 | [012](experiments/012-realtime-forward.md) | 됨. 시험용 수신 서버까지 확인 |

---

## 5. 정해야 할 것

| 항목 | 선택지 | 언제 정하나 |
|---|---|---|
| 이벤트 전송 경로 | OTLP로 바로 전송 / JSON 파일로 남기고 Collector가 읽음 | 006 결과를 보고 |
| 필드 이름 기준 | OTel Semantic Conventions / ECS(Elastic Common Schema) | Loki를 유지하면 OTel. Elastic 탐지 규칙을 쓰려면 ECS로 바꿔야 한다(공식 문서). 006 시작 전에 확정 |
| 보안 이벤트 저장소 | Loki / Elastic / 둘 다 | 008의 제안: 앱 관측은 Loki 유지, 해킹 탐지가 목적이면 Elastic Security. 해킹 탐지는 Elastic 룰로 하기로 하고 012를 진행했다 |
| 공통 모듈(SDK)로 분리 | `common`에 두기 / 별도 starter로 분리 | 006 이후. 두 모드에서 같은 결과가 나오는지 확인하기 전에는 나누지 않는다 |

### 이번 범위에서 뺀 것
- 로그 엔진, SIEM, EDR 자체 개발
- AI를 이용한 사고 조사 자동화. 데이터가 빠짐없이 모인다는 것을 확인한 뒤에 다룬다.

---

## 6. 미리 확인한 사실

2026-12-25에 공식 문서와 로컬 환경에서 확인했다. 실험으로 확인한 것은 따로 표시했다.

| 내용 | 출처 |
|---|---|
| Collector의 sending queue는 기본이 메모리라서 비정상 종료 시 큐에 있던 데이터를 잃는다. `file_storage` 확장을 만들고 exporter의 `sending_queue.storage`에 지정하면 디스크에 남는다 | [Collector Resiliency](https://opentelemetry.io/docs/collector/resiliency/) |
| `file_log` receiver는 `storage`를 지정하지 않으면 읽은 위치를 메모리에만 둔다. 재시작하면 `start_at`(기본 `end`)부터 읽는다 | [filelogreceiver README](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/receiver/filelogreceiver/README.md) |
| 지금 쓰는 Collector contrib 0.167.0에 `file_log`, `journald`, `syslog`, `filter`, `transform`, `redaction`, `routing`, `file_storage`, `elasticsearch`가 들어 있다 | `otelcol-contrib components` 출력 |
| OBI는 커널 5.8 이상(RHEL 계열은 백포트가 있는 4.18 이상)과 BTF가 필요하다. Java(JDK 8 이상)를 지원한다 | [OBI 문서](https://opentelemetry.io/docs/zero-code/obi/) |
| Tetragon은 커널 4.19 이상과 BTF가 필요하다. 필수 커널 옵션 목록 중 로컬 커널에 없는 것은 `CONFIG_BPF_KPROBE_OVERRIDE`(차단용)와 `CONFIG_HAVE_BPF_JIT`다. 뒤의 것은 `CONFIG_HAVE_EBPF_JIT=y`가 대신하는 것으로 보이며, 실험 009에서 없는 상태로도 실행됐다 | [Tetragon FAQ](https://tetragon.io/docs/installation/faq/), 로컬 `/proc/config.gz` |
| Tetragon 최신 정식 버전은 v1.8.0(2026-10-30)이다. JSON 파일 출력은 기본으로 꺼져 있고 `--export-filename`으로 켠다 | [Releases](https://github.com/cilium/tetragon/releases), [Daemon 설정](https://tetragon.io/docs/reference/daemon-configuration/) |
| Tetragon은 정책 없이 `process_exec`, `process_exit`를 내보낸다. 네트워크와 파일 이벤트에는 `TracingPolicy`가 필요하다 | [Events](https://tetragon.io/docs/concepts/events/), [Network](https://tetragon.io/docs/getting-started/network/), [File](https://tetragon.io/docs/getting-started/file-events/) |
| 로컬 Docker Desktop(WSL2) 커널은 6.18이고 `/sys/kernel/btf/vmlinux`가 있다. 두 도구의 버전과 BTF 조건은 맞는다. Tetragon은 실험 009에서 실행을 확인했고 OBI는 미검증이다 | 로컬 확인 |
