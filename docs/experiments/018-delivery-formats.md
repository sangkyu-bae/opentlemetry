# 018. 윗단이 HTTP, Kafka, syslog 중 무엇으로 받든 보내기

- 상태: 완료
- 실행일: 2026-12-30 ~ 2026-12-31
- 영향을 주는 모드: 없음. 전달 프로그램(`infra/elastic/forwarder/`)만 바꾼다
- 선행: [012](012-realtime-forward.md)는 HTTP로만 보냈다

## 가설

| # | 가설 |
|---|---|
| H1 | 보내는 방법만 바꾸면 탐지, 대응 구분, 요청 찾기는 그대로 쓸 수 있다 |
| H2 | Kafka는 HTTP와 같은 수준으로 보낼 수 있다. 받았다는 응답(acks)이 있기 때문이다 |
| H3 | syslog TCP는 보내는 데 성공해도 받는 쪽이 읽지 못한 알림이 빠진다. syslog에는 받았다는 응답이 없다 |
| H4 | syslog TCP에서 알림마다 연결을 닫고 상대가 닫기를 기다리면 응답 대신 쓸 수 있다 |
| H5 | syslog UDP는 받는 쪽이 꺼져 있으면 알림이 빠지고, 보내는 쪽은 그것을 모른다 |
| H6 | 공격자가 명령을 길게 쓰면 syslog 메시지가 잘려서 알림을 읽을 수 없게 된다 |
| H7 | 공격자가 명령에 줄바꿈이나 구분 문자를 넣으면 가짜 알림을 끼워 넣거나 필드를 바꿀 수 있다 |

## 설정

보내는 부분만 `forwarder/deliver.py`로 떼어냈다. 주소의 앞부분이 방법을 정한다.

```mermaid
flowchart LR
    alerts[("Elastic 알림")] --> forward["forward.py<br/>읽기, 대응 구분, 요청 찾기"]
    forward -->|"deliver(body)"| deliver["deliver.py<br/>형식 바꾸기, 길이 맞추기"]
    deliver -->|"http(s)://"| http[HTTP 서버]
    deliver -->|"kafka://"| kafka[(Kafka)]
    deliver -->|"syslog+tls:// , syslog+tcp:// , syslog+udp://"| syslog[syslog 서버]
```

| 환경 변수 | 뜻 |
|---|---|
| `TARGET_URL` | `https://host/path`, `kafka://broker:9092/topic`, `syslog+tls://host:6514`, `syslog+tcp://host:514`, `syslog+udp://host:514` |
| `TARGET_FORMAT` | `json`(기본) 또는 `cef` |
| `TARGET_MAX_BYTES` | 한 건의 최대 길이. 기본값은 UDP 1,400, TCP와 TLS 8,000, 나머지 900,000바이트에서 syslog 머리말만큼 뺀 값 |
| `TARGET_AUTH` | HTTP의 `Authorization` 헤더 |
| `TARGET_CA`, `TARGET_CERT`, `TARGET_KEY` | HTTPS와 syslog TLS의 인증서 |
| `KAFKA_CONF` | Kafka 접속 설정. `키=값`을 `;`로 잇는다. 값에 `;`는 쓸 수 없다 |
| `SYSLOG_CONFIRM` | `false`면 받았는지 확인하지 않는다. 받는 제품이 연결을 닫지 않을 때만 쓴다 |
| `STATE_ID` | 윗단이 여러 곳이면 전달 프로그램을 하나씩 띄우고 이 값을 다르게 준다 |

받았는지 확인하는 방법은 이렇게 다르다.

| 방법 | "받았다"의 근거 |
|---|---|
| HTTP | 2xx 응답 |
| Kafka | `acks=all` 응답. `enable.idempotence`를 켰다 |
| syslog TCP, TLS | 보낸 뒤 쓰기 쪽을 닫고, 상대가 연결을 닫을 때까지 기다린다. 보낸 것이 모두 확인(ACK)됐는지도 본다 |
| syslog UDP | 없다 |

시험용으로 받는 쪽은 rsyslog 8.2410(길이 한도는 기본값 8KB)과 Kafka 4.3.2를 따로 띄웠다. 다른 서비스가 쓰는 Kafka는 건드리지 않는다.

## 재현 절차

```bash
python -I scripts/request_shell.py up      # 실험 016 의 준비
python -I scripts/delivery_lab.py up
python -I scripts/delivery_lab.py stream   # 받는 쪽이 얼고 죽을 때 빠지는 수
python -I scripts/delivery_lab.py check    # 실제 공격, 긴 명령, 특수 문자
python -I scripts/delivery_lab.py outage   # 받는 쪽이 죽은 동안의 실제 공격
python -I scripts/delivery_lab.py down
```

## 결과

### 받는 쪽이 얼었다가 죽을 때 (`stream`)

초당 20건씩 600건을 보냈다. 8초에 받는 쪽이 얼고(응답 없음), 4초 뒤에 죽고, 다시 6초 뒤에 떴다. 2차는 아래의 인증서 문제를 고친 뒤에 다시 잰 것이다.

| 방법 | 1차 빠짐 | 2차 빠짐 |
|---|---|---|
| HTTP | 0건 | 0건 |
| Kafka | 0건 | 0건 |
| syslog TCP | 0건 | 0건 |
| syslog TLS | 0건 | 0건 |
| syslog UDP | **227건** | **305건** |
| syslog TCP, 연결을 계속 열어 둠 (흔한 방식) | **87건** | **102건** |

- 연결을 열어 두면 얼어 있던 4초 동안의 알림이 받는 쪽 운영체제의 버퍼에만 들어간다. 보내기는 성공하므로 빠진 것을 모른다.
- 얼지 않고 바로 죽은 경우에는 흔한 방식도 1건만 빠졌다. 받는 쪽이 느려졌을 때가 더 위험하다.
- 바로 죽은 경우에 Kafka와 syslog TLS는 1건씩 두 번 왔다. 받는 쪽은 `id`로 중복을 걸러야 한다.

### 실제 공격을 모든 방법으로 받기 (`check`)

웹 요청으로 셸을 실행하는 공격 4개를 보냈다. 전달 프로그램 다섯 개가 같은 Elastic 알림을 읽어 각자의 윗단으로 보냈다.

| 받는 방법 | 알림 | HTTP와 같음 | 공격자 IP 확인됨 | 12.5KB 명령 |
|---|---|---|---|---|
| HTTP (JSON) | 4건 | 4/4 | 4/4 | 그대로 |
| Kafka (JSON) | 4건 | 4/4 | 4/4 | 그대로 |
| syslog TCP (JSON) | 4건 | 4/4 | 4/4 | 6.9KB로 줄임 |
| syslog TLS (CEF) | 4건 | 4/4 | 4/4 | 6.3KB로 줄임 |
| syslog UDP (CEF) | 4건 | 4/4 | 4/4 | 1.1KB로 줄임 |

같은 명령을 대비 없이 syslog로 보내면 이렇게 된다.

| 명령에 넣은 것 | 대비하지 않으면 | 대비 |
|---|---|---|
| 12.5KB 길이 | rsyslog가 8KB에서 자른다. JSON이 깨져서 알림을 읽을 수 없다 | 긴 글자의 앞과 뒤만 남기고, 줄인 필드 이름을 `truncated`에 적는다. 원본은 `id`로 Elasticsearch에서 찾는다 |
| 줄바꿈 + 가짜 syslog 줄 | `action: block, block_ip: 8.8.8.8`인 **가짜 알림이 들어간다** | 길이를 먼저 적어서 보낸다(RFC 6587 octet counting). 값의 줄바꿈도 `\n`으로 바꾼다 |
| ` act=block` | CEF의 대응이 `review`에서 **`block`으로 바뀐다** | `=`와 `\` 앞에 `\`를 붙인다. 머리말의 세로줄도 마찬가지다 |

형식 변환은 고약한 글자를 무작위로 섞은 5,500건을 규격대로 다시 읽어서 확인했다. 원래 값과 다른 것은 없었다.

### 받는 쪽이 죽은 동안의 공격 (`outage`)

| 방법 | 얼어 있을 때의 공격 | 죽어 있을 때의 공격 | 다시 뜬 뒤의 공격 |
|---|---|---|---|
| HTTP, Kafka, syslog TCP, syslog TLS | 도착 | 도착 | 도착 |
| syslog UDP | ❌ 빠짐 | ❌ 빠짐 | 도착 |

다시 뜬 뒤 첫 생존 신호는 syslog가 4~5초, HTTP가 12초, Kafka가 27초 만에 왔다. Kafka는 브로커가 뜨는 시간이 들어 있다.

### 인증서를 거절당하면 알림이 조용히 사라졌다

처음 만든 코드는 상대가 연결을 닫으면 받은 것으로 쳤다. 인증서 없이 보내 보니 받는 쪽에는 기록이 없는데 "보냄"으로 적혔다. 인증서가 만료되는 날부터 모든 알림이 사라지고 아무도 모르는 상태가 된다.

- rsyslog 8.2410은 받았을 때도, 거절했을 때도 TLS의 마침 인사(`close_notify`) 없이 연결만 닫는다. 닫힌 모양으로는 구별할 수 없다.
- 읽지 않고 닫은 연결에 보낸 데이터는 받는 쪽 운영체제가 확인(ACK)하지 않고 거부(RST)한다. 그래서 확인되지 않은 데이터가 남았는지 본다(`TIOCOUTQ`, 리눅스 전용).
- 고친 뒤 TLS 1.2와 1.3에서 거절되는 전송을 300건씩 했다. "보냄"으로 잘못 안 것은 0건이다. 정상 전송 900건은 모두 도착했다.

## 결론

| # | 결과 |
|---|---|
| H1 | ✅ 맞다. 룰, 대응 구분, 요청 찾기는 고치지 않았다 |
| H2 | ✅ 맞다. 빠진 것이 없었다 |
| H3 | ✅ 맞다. 받는 쪽이 4초 얼었을 때 87건, 102건이 빠졌다 |
| H4 | 반만 맞다. 연결이 닫힌 것만 보면 거절당한 것도 받은 것으로 안다. 보낸 것이 확인됐는지까지 봐야 한다 |
| H5 | ✅ 맞다. 꺼져 있던 시간만큼 빠졌다 |
| H6 | ✅ 맞다. JSON이 깨져서 읽을 수 없었다 |
| H7 | ✅ 맞다. 가짜 차단 알림을 넣을 수 있었다 |

### 무엇을 고를까

| 윗단이 하는 일 | 권하는 방법 |
|---|---|
| 자동 차단 | HTTPS, Kafka(SASL과 TLS), syslog TLS(양쪽 인증서). 보내는 쪽을 확인할 수 있어야 한다 |
| 사람이 확인하거나 기록 | 위와 같음. 안쪽 망이면 syslog TCP도 된다 |
| UDP만 받는 장비 | 기록용으로만 쓴다. 차단용 알림은 다른 방법으로 한 번 더 보낸다 |

- **인증이 없는 syslog TCP와 UDP로는 자동 차단을 하지 않는다.** 망 안의 누구나 "이 IP를 막아라"를 보낼 수 있다.
- 받는 쪽은 `id`로 중복을 거르고, 생존 신호(`type: heartbeat`)가 30초 넘게 오지 않으면 고장으로 본다.
- `truncated`가 있으면 줄어든 알림이다. 처리에 쓰는 `id`, `rule_id`, `action`, `block_ip`는 줄이지 않는다.

### CEF에서 필드가 들어가는 곳

| CEF | 알림의 필드 | CEF | 알림의 필드 |
|---|---|---|---|
| `externalId` | `id` | `src`, `dst`, `dpt` | 접속한 쪽 IP, 접속한 곳의 IP와 포트 |
| `cat` | `type` (`alert`, `web`, `heartbeat`) | `cs1` (command) | 실행한 명령 |
| `act` | `action` (`block`, `review`, `log`) | `cs2` (blockIp) | 막을 IP |
| `dhost`, `duser` | 서버, 계정 | `cs3` (webIps), `cs4` (webConfirmed) | 웹 공격자 IP와 확인 여부 |
| `dproc`, `sproc` | 프로세스, 부모 프로세스 | `cs5` (container) | 컨테이너나 pod |
| `filePath`, `msg` | 파일, 이유 | `cs6` (alertId) | `web`이 가리키는 원래 알림 |

## 기존 실험 다시 확인

전달 프로그램을 고친 뒤 앞선 실험의 시험을 다시 돌렸고 모두 통과했다.

| 시험 | 결과 |
|---|---|
| `elastic_forward.py check` (012, 013, 014) | 공격 28가지 모두 도착. 도착까지 중앙 6.8초, 최대 13.0초 |
| `elastic_forward.py outage`, `cut` | 장애 6가지와 2분 30초 단절 모두 통과 |
| `request_shell.py check` (016) | 모두 통과 |

`web_attacker.py check`(015), `container_lab.py check`(017), `elastic_forward.py normal`은 다시 돌리지 않았다.

## 한계와 미검증

- 받는 쪽이 **읽은 것**까지만 확인한다. 읽고 나서 디스크에 쓰기 전에 죽으면 알 수 없다. 끝까지 보장해야 하면 Kafka를 쓴다.
- 앞에 로드밸런서가 있으면 syslog의 확인은 로드밸런서가 읽었다는 뜻이 된다.
- 연결을 닫지 않는 제품에는 `SYSLOG_CONFIRM=false`가 필요하고, 그러면 알림이 빠질 수 있다.
- 받는 쪽 서버와 전달 프로그램이 메모리를 약 0.4GB 더 쓴다. 메모리가 모자란 PC에서는 VM까지 함께 느려져서 시험이 실패한다.
- 무작위 글자 5,500건과 인증서 거절 600건은 한 번만 한 확인이라 스크립트를 저장소에 넣지 않았다. `check`는 정해 둔 명령 4개와 인증서 3가지만 확인한다.
- 실제 SIEM이나 방화벽 제품에는 보내 보지 않았다. rsyslog와 Kafka로만 확인했다.
- 이 실험은 HTTP와 인증 없는 Kafka로만 했다. HTTPS와 Kafka의 인증 접속은 [019](019-delivery-auth.md)에서 확인했고, 지금 `delivery_lab.py`는 인증을 켠 Kafka와 HTTPS로 돈다.
- Kafka 브로커 한 대로 시험했다. 여러 대일 때의 복제는 미검증이다.
