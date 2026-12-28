# 008. 같은 공격을 Loki + Grafana와 Elastic Security로 잡아 보기

- 상태: **완료.** 어느 한쪽이 다 잡지 못한다. 서로 놓치는 것이 다르다
- 실행일: 2026-12-27 ~ 28
- 환경: 실험 010, 011의 VM + Elasticsearch, Kibana, Elastic Agent 9.5.9 (무료 Basic 라이선스)
- 재현: `python -I scripts/ebpf_lab.py vm-up` → `python -I scripts/elastic_lab.py up` → `python -I scripts/elastic_lab.py check` → `python -I scripts/elastic_lab.py down`
- 화면: http://localhost:5601 → Security → Alerts. 사용자는 `elastic`, 비밀번호는 `infra/elastic/.env`의 `ELASTIC_PASSWORD`

## 배경

실험 011의 알림 규칙은 직접 만들었고, 비밀번호 대입과 `authorized_keys` 변경은 잡지 못한다. Elastic Security에는 이런 규칙이 이미 들어 있다. 직접 더 만들지, Elastic을 쓸지 정하기 위해 같은 서버에 같은 공격을 하고 양쪽을 비교한다.

처음 계획은 주문 API의 보안 이벤트로 비교하는 것이었다. 앱 이벤트(실험 006)가 아직 없어서, 이미 있는 SSH 시나리오로 바꿨다.

```mermaid
flowchart LR
    attack["client<br/>(공격하는 쪽)"] -->|SSH| vm
    subgraph vm["VM (Ubuntu 24.04)"]
        tet["Tetragon + Collector"]
        agent["Elastic Agent<br/>System + Elastic Defend"]
    end
    tet -->|OTLP| loki[Loki] --> g["Grafana 규칙<br/>(실험 011)"]
    agent -->|ECS 문서| es[Elasticsearch] --> k["Kibana 탐지 규칙<br/>(기본 제공 + 직접 작성)"]
```

## 비교 조건

- 두 감시 도구를 같은 VM에 함께 설치하고 공격은 한 번만 한다. 그래야 같은 사건을 비교할 수 있다.
- Elastic은 무료(Basic)로만 쓴다. 체험판을 켜면 유료 기능이 섞인다.
- 기본 제공 규칙은 고치지 않는다. 우리 규칙과 같은 조건의 규칙은 따로 만든다.
- 비밀번호 로그인은 검증하는 동안만 켠다. VM 계정에는 비밀번호가 없어서 성공할 수 없고, 성공은 키로만 한다.

## 설정

| 파일 | 내용 |
|---|---|
| `infra/elastic/docker-compose.yml` | Elasticsearch(힙 1GB)와 Kibana. 로컬에서만 접속된다 |
| `infra/elastic/kibana.yml` | 탐지 규칙에 필요한 암호화 키, 사용 통계 전송 끄기 |
| `scripts/elastic_lab.py` | Agent 정책, VM에 Agent 설치, 규칙 켜기, 비교 |

켠 규칙은 기본 제공 6개와 직접 만든 1개다. 직접 만든 규칙은 실험 011과 같은 조건을 EQL로 옮긴 것이고, **순서를 볼 수 있다**는 점이 다르다.
```
sequence by source.ip with maxspan=10m
  [authentication where event.action == "ssh_login" and event.outcome == "failure"] with runs=3
  [authentication where event.action == "ssh_login" and event.outcome == "success"]
```

`up`은 처음에 약 10분 걸린다. 그중 3분 반은 VM이 Elastic Agent(425MB)를 받는 시간이다. `check`는 약 2분이고, 결과가 아래 표와 달라지면 실패로 끝난다.

## 가설과 결과

VM과 Elastic을 모두 지우고 처음부터 다시 만들어서 같은 결과가 나오는 것을 확인했다. 굵은 글씨는 예상과 다른 결과다.

| # | 상황 | Grafana (011) | Elastic 기본 규칙 | Elastic에 직접 만든 규칙 |
|---|---|---|---|---|
| B1 | 없는 계정으로 3번 실패한 뒤 성공 | 알림 | 없음 (15초에 25번부터) | 알림 |
| B1k | 있는 계정인데 키가 거부됨 3번, 그 뒤 성공 | 알림 | 없음 | **없음. 실패로 읽지 않는다** |
| B2 | 성공한 뒤 3번 실패 (순서가 반대) | 잘못된 알림 | 없음 | 없음 (순서를 본다) |
| B3 | 비밀번호로 30번 실패한 뒤 키로 성공 | **알림** (10번으로 센다) | 알림 | 알림 |
| B3m | 같은 공격인데 접속마다 6번을 꽉 채움 | **없음. 0번으로 센다** | 알림 | 알림 |
| B4 | 비밀번호로 72번 실패만 | 없음 | 알림 (30초에 60번부터) | 없음 |
| B5 | `authorized_keys`에 키 추가 (계정 2개) | 기록도 없음 | **2건 중 1건만 알림** | - |
| B6 | systemd 서비스 등록 | 기록도 없음 (셸 안에서 파일을 쓴 경우) | 알림 | - |
| B7 | sshd 설정 파일 변경 | 파일 기록만 | 알림 | - |

처음 보는 IP의 접속 규칙은 접속에 성공한 새 IP 5개 모두에 알림을 냈다.

### 걸린 시간
30번 실패한 뒤 성공하는 공격을 43초 간격으로 8번 하고, 성공부터 알림까지 쟀다.

| 규칙 | 실행 주기 | 잡은 수 | 최소 / 중앙 / 최대 |
|---|---|---|---|
| Grafana | 10초 | 8 / 8 | 6 / 10 / 15초 |
| Elastic, 직접 만든 규칙 | 1분 | 8 / 8 | 5 / 28 / 53초 |
| Elastic, 기본 규칙 | 5분 | **6 / 8** | 12 / 166 / 272초 |

기본 규칙이 놓친 2번은 25번 실패와 성공 사이가 15.9초, 16.7초였다. 기준인 15초를 1~2초 넘겼을 뿐인데 빠졌다.

#### 주기를 똑같이 10초로 맞추면
위 차이는 대부분 실행 주기 때문이다. 직접 만든 Elastic 규칙을 10초 주기로 바꾸고, 3번 실패한 뒤 성공하는 공격을 6.3초 간격으로 8번 해서 다시 쟀다. VM 시계 차이(3.6초, 오차 0.8초)는 뺐다.

| | 잡은 수 | 최소 / 중앙 / 최대 |
|---|---|---|
| Grafana → webhook 수신기 도착 | 8 / 8 | 9.9 / 14.1 / 18.4초 |
| Elastic → 알림 생성 | 8 / 8 | 4.5 / 7.9 / 12.2초 |
| Elastic → 1초마다 API로 읽어 가는 프로그램이 봄 | 8 / 8 | 7.0 / 10.2 / 14.1초 |

- **Elastic이 느린 것이 아니라 기본 주기(5분)가 긴 것이다.** 기본 제공 규칙의 주기도 무료 라이선스에서 10초로 바뀌는 것을 확인했다.
- **무료로도 밖으로 넘길 수 있다.** webhook은 유료지만 알림을 API로 읽어 가면 된다. 읽어 가는 프로그램은 직접 만들어야 한다.
- Kibana의 최소 주기 설정(`minimumScheduleInterval`)은 기본값이 1분이지만 10초도 받아들였다. 규칙 1개만 10초로 돌렸고, 여러 개일 때의 부하는 재지 않았다.
- 이 측정은 일회용 스크립트로 했고 저장소에 넣지 않았다. `check`로는 재현되지 않는다.

### 자원과 비용
| | Elastic | 지금 |
|---|---|---|
| 서버 쪽 메모리 | 약 2.5GB (Elasticsearch 1.7GB, Kibana 0.9GB) | 약 0.7GB (Loki, Grafana, Collector) |
| 감시 대상 VM의 메모리 | 약 580MB | 약 200MB |
| 무료로 알림을 보낼 수 있는 곳 | Elasticsearch 색인, 서버 로그뿐. 메일, Slack, webhook은 Gold 이상 | 제한 없음 |

### 추천 규칙을 켰을 때
기본 규칙 2,347개 중 리눅스용이면서 우리 데이터로 돌 수 있고 "추천"으로 표시된 것이 62개다.
- 패키지 설치, 계정 생성, 서비스 등록, cron 추가 같은 평범한 작업에는 **알림이 0건**이었다. 한 번 해 본 결과라 운영 환경의 소음을 보장하지는 않는다.
- B1~B7 공격에도 **알림이 0건**이었다. 위에서 알림을 낸 기본 규칙에는 추천 표시가 없어서 직접 골라 켜야 한다.
- 비교용으로 켠 "systemd 서비스 생성"은 정상적인 서비스 등록에도 알림을 냈다.
- 2개는 필요한 필드(`http.request.method`)가 없어 실행에 실패했다. 켜져 있어도 돌지 않는 규칙이 있을 수 있으므로 실행 상태를 봐야 한다.

## 예상과 달랐던 것

- **실험 011은 비밀번호 횟수가 아니라 접속 횟수를 센다.** 그래서 비밀번호 공격을 못 잡는다는 기존 문서의 설명은 절반만 맞다. 접속을 3번 이상 나눠 하면 잡고, 접속마다 6번(`MaxAuthTries`)을 채우면 sshd가 `Disconnecting authenticating user ...`로 끊는데 이 줄을 읽지 않아 0번이 된다.
- **Elastic의 System 연동은 키가 거부된 접속을 실패로 세지 않는다.** `Failed ...`와 `Invalid user`만 읽고 `Connection closed by authenticating user`는 읽지 않는다. sshd 기본 로그 수준에서는 키 거부가 이 줄로만 남았다.
- **`authorized_keys` 규칙은 매번 알리지 않는다.** "이 서버에서 5일 안에 처음 이 파일을 바꾼 프로그램"일 때만 알린다. 관리자가 `bash`로 키를 추가한 뒤 5일 안에 공격자가 `bash`로 심으면 조용하다.
- **공격 1번에 알림이 여러 개 오고, 그 때문에 다른 알림이 빠질 수 있다.** B4 한 번에 4~5건이 왔다. 이 규칙은 한 번 실행에 5건까지만 만들고, 넘으면 "일부 알림을 만들지 못했다"는 경고(`partial failure`)만 남긴다. 한 공격자가 요란하게 시도하면 같은 시간의 다른 공격이 가려질 수 있다. 알림을 묶는 기능(alert suppression)은 유료다.

## 설치하면서 걸린 것

- **Tetragon과 Elastic Agent는 같은 포트(6789)를 쓴다.** 겹치면 Agent가 뜨지 못하는데 설치 명령은 오류 없이 계속 기다린다. 그동안 메모리가 1.4GB까지 늘어 VM에서 강제 종료됐다. Tetragon의 `health-server-address`를 옮기자 설치에 쓰는 메모리가 56MB로 줄었다.
- **명령어 인자는 Tetragon이 그대로 기록한다.** Agent 설치 토큰을 인자로 넘기면 Loki에 남는다. 파일로 넘겼고, Loki에 경로만 남은 것을 확인했다.
- **PC가 절전했다 깨면 VM 시계만 늦는다.** 규칙은 최근 몇 분만 보므로 시계가 틀리면 양쪽 다 아무것도 찾지 못한다. `check`는 시작할 때 시계를 맞춘다.

## 결론

```mermaid
flowchart TD
    q["무엇이 목적인가?"] -->|"앱 trace 와 서버 이벤트를<br/>한 화면에서 본다"| l["Loki + Grafana 유지<br/>빠진 탐지만 채운다"]
    q -->|"해킹을 탐지해서<br/>다른 시스템에 넘긴다"| e["Elastic Security<br/>규칙을 고르고 주기를 줄인다<br/>+ 알림을 읽어 가는 프로그램"]
```

- **앱 관측이 목적이면 Loki + Grafana를 유지한다.** 메모리가 약 1/4이고 webhook을 바로 쓸 수 있다. 놓친 것은 읽는 로그와 감시 경로를 늘리면 채울 수 있을 것으로 본다(미검증).
- **해킹 탐지가 목적이면 Elastic Security가 낫다.** 더 많은 공격을 잡았고, 순서를 봐서 잘못된 알림이 없었으며, 주기를 맞추면 속도도 뒤지지 않았다. 대신 메모리를 더 쓰고, 규칙을 직접 골라 조정하고, 알림을 넘기는 프로그램을 만들어야 한다.
- **Elastic의 장점은 규칙의 양과 순서를 보는 규칙(EQL)이다.** 우리가 생각하지 못한 공격까지 덮으려면 Elastic이 유리하다. 직접 만든 규칙은 B2에서 잘못된 알림을 내지 않았다.
- **"규칙이 있다"와 "잡는다"는 다르다.** 기본 규칙도 기준, 주기, 무엇을 실패로 읽는지를 확인하고 실제로 공격해 봐야 한다.

Loki + Grafana 쪽을 계속 쓴다면 채울 것:
1. `Disconnecting authenticating user`를 실패로 읽고, `Failed password`를 횟수로 센다
2. `~/.ssh/authorized_keys`와 `/etc/systemd/system`의 변경을 감시한다
3. 위 파일이 바뀌면 매번 알린다

## 확인하지 않은 것

- Elastic Defend의 차단 기능. 기록만 하도록 설정했다.
- OTel Collector로 Elasticsearch에 직접 보내는 방법. 공식 문서는 ECS로 바꾸지 않은 외부 Collector 데이터를 지원하지 않는다고 적고 있어 Elastic Agent를 썼다.
- 서버가 여러 대일 때의 메모리와 저장량.
- 유료 기능(머신러닝, 알림 묶기, 공격 요약).
