# 010. 어디서 접속한 누가 무엇을 했는지 잇기

- 상태: **완료.** 접속 IP → 계정 → root 전환 → 실행한 명령이 한 화면에 이어진다
- 실행일: 2026-12-26
- 환경: 실험 009의 VM (Ubuntu 24.04, 커널 6.8.0-155, OpenSSH 9.6p1, systemd 255, Tetragon v1.8.0, Collector contrib 0.167.0)
- 재현: `python -I scripts/ebpf_lab.py vm-up` → `python -I scripts/ebpf_lab.py ssh-check` → `python -I scripts/ebpf_lab.py vm-down`
- 화면: Grafana 대시보드 `SSH 접속 추적 (실험 010)` (`/d/ssh-session`)

## 배경

실험 009에서 eBPF로 "어떤 계정이 무엇을 했는지"까지 보였다. 접속한 곳의 IP는 eBPF 이벤트에 없고 `sshd` 로그에만 있다. 시간이나 계정으로 이으면 같은 계정으로 두 곳에서 동시에 접속했을 때 구분할 수 없으므로, 접속마다 고유한 값이 필요하다.

## 가설

접속하는 컨테이너 두 개가 서로 다른 IP로, **같은 계정과 같은 키로 동시에** 접속한다.

| # | 가설 | 판정 기준 |
|---|---|---|
| S1 | 접속 로그에서 IP, 계정, 키 지문을 꺼낼 수 있다 | 두 접속의 IP가 실제 컨테이너 IP와 같다 |
| S2 | 동시에 접속해도 명령이 섞이지 않는다 | 각 100건이 모두 자기 IP의 접속에 붙는다 |
| S3 | root로 바꾼 뒤의 명령, 네트워크 연결, 파일 변경도 같은 접속에 붙는다 | 세 가지가 모두 접속한 IP로 이어진다 |
| S4 | 로그아웃 뒤에도 남아서 도는 프로세스가 원래 접속에 붙는다 | 부모와 분리한 프로세스가 접속 종료 뒤에 실행한 명령이 같은 IP로 이어진다 |
| S5 | 실패한 접속도 IP와 함께 빠짐없이 남는다 | 없는 계정 1건, 거부된 키 30/30건이 보인다 |
| S6 | 로그를 위조해도 속지 않는다 | `logger -t sshd`로 넣은 줄이 수집되지 않고, 계정 이름에 가짜 IP를 넣어도 진짜 IP가 나온다 |
| S7 | Loki 쿼리 하나로 "IP → root 명령"을 얻는다 | `group_left`로 이은 결과에 IP와 명령이 함께 있다 |
| S8 | 접속에서 벗어나는 방법이 있다 (예상되는 한계) | 실행 기록은 있지만 IP로 이어지지 않는다 |

## 첫 번째 방식: sshd의 PID (S4 실패)

`sshd` 로그의 PID는 접속마다 다르다. Tetragon의 `--enable-ancestors`를 켜면 이벤트마다 조상 프로세스 목록이 들어가므로, 그 안의 `sshd` PID로 이었다.

S4만 실패했다. 원본 이벤트를 비교한 결과다.

| 실행 방법 | 이벤트에 나온 조상 |
|---|---|
| 부모 `bash`가 살아 있을 때 실행 | `sh → setsid → bash → sshd → sshd → sshd → systemd` |
| 부모 `bash`가 먼저 끝난 뒤 실행 | `sh → nohup → systemd` |

부모가 먼저 끝나면 커널이 부모를 `systemd`로 바꾸고, Tetragon은 바뀐 부모를 기록한다. 일반 사용자도 일부러 이렇게 만들 수 있으므로 이 방식은 추적에 쓸 수 없다. 조상 목록이 로그 크기의 66%를 차지하는 문제도 있었다.

## 두 번째 방식: 커널의 audit 세션 번호 (채택)

리눅스 커널은 로그인할 때 프로세스에 `sessionid`를 정하고 자식에게 물려준다. 부모가 끝나거나 `sudo`, `su`를 거쳐도 바뀌지 않는다.

```mermaid
flowchart TB
    sshd["sshd 로그<br/>Accepted ... from IP<br/>PID 2733"]
    logind["systemd-logind 로그<br/>New session 23<br/>LEADER=2733"]
    ebpf["Tetragon 이벤트<br/>명령, 네트워크, 파일<br/>sessionid=23"]
    sshd ---|"app.ssh.connection_id<br/>(부팅 ID + sshd PID)"| logind
    logind ---|"app.session.id<br/>(부팅 ID + 세션 번호)"| ebpf
```

- Tetragon의 기본 `process_exec` 이벤트에는 `sessionid`가 없다. `TracingPolicy`의 `data`(`source: current_task`, `resolve: sessionid`)로 꺼낸다. 명령 실행은 `infra/ebpf/policies/exec-session.yaml`이 담당한다.
- IP와 세션 번호가 같이 있는 로그는 없다. `systemd-logind`의 `New session` 로그가 둘을 이어 준다.
- 번호는 재부팅하면 다시 1부터 시작하므로 부팅 ID 앞 8자리를 붙인다.
- OS 로그 설정은 `infra/ebpf/vm/login.yaml`에 있다.

## 결과

`ssh-check` 8개가 3회 연속 모두 통과했다. 실험 009의 `vm-check` 7개와 `check` 8개도 바뀐 설정으로 다시 통과했다.

| # | 결과 | 내용 |
|---|---|---|
| S1 | ✅ | 두 접속의 IP(172.26.0.12, 172.26.0.13), 계정, 키 지문이 맞다 |
| S2 | ✅ | 각 100/100건이 자기 IP로 이어졌다. 섞인 것 0건 |
| S3 | ✅ | root로 실행한 명령, 네트워크 연결, `/etc/passwd` 변경이 모두 접속한 IP로 이어졌다 |
| S4 | ✅ | 부모와 분리된 프로세스가 로그아웃 뒤에 실행한 명령도 이어졌다 (첫 번째 방식에서는 ❌) |
| S5 | ✅ | 없는 계정 1건, 거부된 키 30/30건이 IP와 함께 남았다 (처음 조건에서는 빠짐. 아래 "거부된 접속이 빠진 문제") |
| S6 | ✅ | `logger`로 넣은 줄 0건, 가짜 IP로 기록된 것 0건 |
| S7 | ✅ | 아래 쿼리로 IP, 계정, 명령이 한 줄에 나왔다 |
| S8 | ✅ | 세 가지 방법 모두 접속에서 벗어났다. 아래 "한계" |

IP와 root 전환 명령을 잇는 쿼리:
```
sum by (app_session_id, app_ebpf_arguments) (count_over_time({service_name="tetragon"} | app_ebpf_policy="exec-session" | process_executable_path=~".*/(sudo|su)" [15m]))
* on (app_session_id) group_left (app_ssh_connection_id)
  (max by (app_session_id, app_ssh_connection_id) (count_over_time({service_name="os-login"} | app_login_event="session" [15m])) > bool 0)
* on (app_ssh_connection_id) group_left (client_address, user_name)
  (max by (app_ssh_connection_id, client_address, user_name) (count_over_time({service_name="os-login"} | app_login_event="accepted" [15m])) > bool 0)
```

대시보드에서 접속을 누르면 나오는 내용:
```
● New session 21 of user appuser.
uid=1000  /usr/sbin/sshd > /bin/bash -c "whoami; curl ..."
uid=1000  /bin/bash > /usr/bin/whoami
uid=1000  /bin/bash > /usr/bin/curl ...                  ★CONNECT 10.0.2.2:45871
uid=0     /usr/bin/sudo > /usr/bin/bash -c "echo ..."    ★WRITE /etc/passwd
uid=0     /usr/bin/sudo > /usr/bin/su - -c "cat /etc/shadow > /dev/null"
```

이벤트 평균 크기: `process_exec` 835바이트, `exec-session` 1,032바이트. 로그인한 사용자의 명령은 두 번 기록되므로 그만큼 양이 늘어난다.

### 거부된 접속이 빠진 문제

처음에는 `sshd` 로그를 실행 파일(`_EXE=/usr/sbin/sshd`)로 골랐다. 한 번은 통과했지만 다시 돌리자 거부된 접속 1건이 빠졌다. 거부된 접속을 60회 만들어 조건별로 비교했다.

| 수집 조건 | 수집 | 일반 사용자가 `logger`로 위조한 줄 |
|---|---|---|
| `_EXE=/usr/sbin/sshd` | 34/60 | 막음 |
| `_SYSTEMD_UNIT=ssh.service` | 50/60 | 막음 |
| `SYSLOG_IDENTIFIER=sshd` | 60/60 | **막지 못함** |
| `SYSLOG_IDENTIFIER=sshd` + `_UID=0` | **60/60** | 막음 |

`_EXE`와 `_SYSTEMD_UNIT`은 journald가 로그를 받은 뒤 `/proc`에서 찾아 채우는 값이다. 거부된 접속의 `sshd`는 로그를 남기고 바로 종료하므로 그사이에 정보가 사라진다. `_UID`는 로그를 보낼 때 커널이 함께 넘기는 값이라 빠지지 않는다. 그래서 이름과 `_UID=0`을 함께 쓴다.

### 한계: 접속에서 벗어나는 방법

| 방법 | 필요한 권한 | 남는 것 |
|---|---|---|
| `sudo systemd-run <명령>` | root | 실행 기록만 남는다. 로그인 사용자도 비어 있다 |
| `systemd-run --user <명령>` | **일반 사용자** | 실행 기록과 로그인 사용자(1000)가 남지만, 세션 번호가 다르다 |
| `/proc/self/loginuid` 덮어쓰기 | root | 세션 번호가 새로 바뀐다. 로그인 사용자도 원하는 값으로 쓸 수 있다 |

실행한 사실은 모두 남는다. 사라지는 것은 "어느 접속에서 했는지"다.

## 결론 / 설계 원칙

1. **접속을 구분하는 값은 PID나 부모 관계가 아니라 커널의 audit 세션 번호로 한다.** 부모 관계는 일반 사용자도 끊을 수 있다.
2. **OS 로그는 이름과 보낸 사용자(`_UID=0`)를 함께 보고 고른다.** 이름만 보면 누구나 `logger`로 가짜 접속 기록을 넣을 수 있다. 실행 파일(`_EXE`)로 고르면 금방 종료하는 프로세스의 로그가 빠진다. `/var/log/auth.log`를 파일로 읽는 방식은 더 약하다. 일반 사용자가 `logger -p auth.info -t "sshd[777]"`로 넣은 줄이 진짜와 똑같은 모양으로 들어갔다.
3. **접속하는 쪽이 정하는 값(계정 이름)이 든 로그는 줄 끝까지 고정해서 해석한다.** 그러지 않으면 계정 이름에 넣은 가짜 IP를 읽을 수 있다.
4. **root를 얻은 뒤의 추적은 완전하지 않다.** root는 세션 번호를 바꿀 수 있다. root 전환 자체를 알림 대상으로 삼고, 로그는 바로 서버 밖으로 보낸다.
5. **수집이 빠지는지는 한 번이 아니라 여러 번 만들어서 센다.** 시점에 따라 달라지는 문제는 한 번으로는 통과할 수 있다.
6. 잇는 일은 Collector가 아니라 조회할 때 한다. Collector는 이벤트를 하나씩만 보므로 앞서 온 로그인 정보를 기억하지 못한다. 대신 모든 로그에 이을 수 있는 값을 붙여 둔다.

## 미검증 / 다음 단계

- 키 인증만 시험했다. 비밀번호 인증 실패(`Failed password`)는 해석하지 않는다. 비밀번호를 틀리다가 접속을 끊으면 접속 1번이 실패 1번으로 나오고, 6번을 채워 sshd가 끊으면 나오지 않는다([실험 008](008-loki-vs-elastic.md)).
- OpenSSH 9.8부터는 접속을 처리하는 실행 파일이 `sshd-session`으로 나뉜다고 알려져 있다. 그런 서버에서는 로그의 이름도 달라질 수 있으므로 `login.yaml`의 조건을 다시 확인해야 한다.
- root는 `_UID=0`으로 로그를 보낼 수 있으므로 root의 위조는 막지 못한다.
- `auditctl --loginuid-immutable`로 세션 번호 변경을 막을 수 있는지 확인하지 않았다.
- 접속에서 벗어난 실행(위 표)을 찾아내는 쿼리는 만들지 않았다.
- 조회 기간 안에 접속 기록이 있어야 이어진다. 며칠 동안 유지된 접속은 기간을 넓혀야 한다.
- 원래 계획에 있던 "앱 이벤트와 잇기"는 하지 않았다. 앱의 trace와는 공통 값이 없다.
- 접속하는 두 컨테이너는 같은 네트워크에 있다. NAT나 프록시, 경유 서버(bastion)를 거치면 그 장비의 IP가 나온다.
