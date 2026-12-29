# eBPF로 서버 감시하기: 무엇을 만들었나

리눅스 서버에 **어디서 접속한 누가 무엇을 했는지**를 자동으로 기록하고, Grafana 한 화면에서 따라갈 수 있게 만들었다.
이 문서는 전체를 처음 보는 사람을 위한 설명이다. 검증 과정과 수치는 실험 문서에 있다.

| 알고 싶은 것 | 문서 |
|---|---|
| 무엇을 만들었고 어떻게 동작하는가 | 이 문서 |
| eBPF 이벤트가 정말 맞게 들어오는가 | [실험 009](experiments/009-ebpf-server-events.md) |
| 접속 IP와 명령을 어떻게 이었는가 | [실험 010](experiments/010-ssh-session.md) |
| 앞으로 무엇을 할 것인가 | [보안 관측 계획](SECURITY-OBSERVABILITY.md) |

---

## 1. 왜 만들었나

실험 001~005의 Java Agent와 Micrometer는 **애플리케이션 안**에서 일어난 일만 본다. 누군가 서버에 SSH로 들어와 `curl`을 실행하거나 `/etc/passwd`를 고쳐도 trace에는 아무것도 남지 않는다.

리눅스 커널은 이 일들을 모두 거친다. 커널에서 감지하면 어떤 프로그램으로 했든 보인다. 이때 쓰는 기술이 eBPF이고, 여기서는 eBPF 도구인 **Tetragon**을 썼다.

## 2. 전체 구조

```mermaid
flowchart LR
    client["접속하는 쪽<br/>(client 컨테이너)"] -->|SSH| sshd
    subgraph vm["target-vm: 감시 대상 서버 (Ubuntu 24.04 VM)"]
        sshd["sshd"] --> cmd["실행한 명령<br/>curl, sudo, su ..."]
        cmd -.->|커널에서 감지| tetragon["Tetragon<br/>(eBPF)"]
        sshd --> journal["journald<br/>(OS 로그)"]
        tetragon -->|JSON 파일| agent["Collector"]
        journal --> agent
    end
    agent -->|OTLP| gw["기존 Collector"]
    subgraph stack["기존 관측 스택 (설정 변경 없음)"]
        gw --> loki[(Loki)] --> grafana["Grafana<br/>SSH 접속 추적"]
    end
```

| 구성 요소 | 하는 일 | 파일 |
|---|---|---|
| target-vm | 감시 대상 서버. Docker 컨테이너 안에서 도는 진짜 VM이라 커널이 따로 있다 | `infra/ebpf/vm/` |
| Tetragon | 명령 실행, 네트워크 연결, 중요 파일 쓰기를 커널에서 감지한다 | `infra/ebpf/policies/` |
| Collector (VM 안) | Tetragon 이벤트와 OS 로그를 읽어 필요한 값을 꺼내고 기존 Collector로 보낸다 | `infra/ebpf/collector.yaml`, `infra/ebpf/vm/login.yaml` |
| Grafana 대시보드 | 알림, 접속 목록, root 전환 목록, 접속별 활동을 보여 준다 | `infra/grafana/provisioning/dashboards/ssh-session.json` |
| Grafana 알림 규칙 | 여러 번 실패한 IP가 접속에 성공하거나 감시가 끊기면 알린다 ([실험 011](experiments/011-ssh-alert.md)) | `infra/grafana/provisioning/alerting/ssh.yaml` |
| 검증 스크립트 | VM을 띄우고, 접속해서 여러 일을 해 본 뒤, Loki에 맞게 들어왔는지 판정한다 | `scripts/ebpf_lab.py` |

VM을 쓰는 이유는 Docker Desktop의 컨테이너에서는 "누가 했는지"가 빠지기 때문이다. 같은 Tetragon이 VM에서는 정확했다.

## 3. 무엇이 기록되나

| 일어난 일 | 기록되는 내용 | 어디서 |
|---|---|---|
| SSH 접속 성공 | IP, 계정, 사용한 키의 지문 | `sshd` 로그 |
| SSH 접속 실패 | IP, 시도한 계정 | `sshd` 로그 |
| 명령 실행 | 프로그램, 인자, 부모 프로그램, 현재 권한, 처음 로그인한 사용자 | Tetragon |
| 외부로 TCP 연결 | 위 내용 + 목적지 IP와 포트 | Tetragon (`tcp-connect`) |
| 중요 파일 쓰기 | 위 내용 + 파일 경로 | Tetragon (`file-write`) |

감시하는 파일은 `/etc/passwd`, `/etc/shadow`, `/etc/sudoers`, `/etc/ssh/`로 시작하는 경로다.

## 4. 어떻게 이어지나

가장 어려운 부분이다. IP는 `sshd` 로그에만 있고, 실행한 명령은 Tetragon 이벤트에만 있다. 둘에 공통으로 들어 있는 값이 없어서 `systemd-logind` 로그를 가운데에 둔다.

```mermaid
flowchart LR
    A["① sshd 로그<br/>IP, 계정<br/>+ sshd PID"]
    B["② logind 로그<br/>sshd PID<br/>+ 세션 번호"]
    C["③ Tetragon 이벤트<br/>세션 번호<br/>+ 명령"]
    A ---|"app.ssh.connection_id"| B ---|"app.session.id"| C
```

실제로 한 번 접속해서 나온 값이다. `5b08628a`는 부팅 ID로, 재부팅 뒤에 같은 번호가 다시 나와도 구분하려고 붙였다.

| 로그 | `app.ssh.connection_id` | `app.session.id` | 이 로그에만 있는 정보 |
|---|---|---|---|
| ① sshd | `5b08628a-1678` | | IP `172.26.0.13`, 계정 `appuser` |
| ② logind | `5b08628a-1678` | `5b08628a-7` | |
| ③ Tetragon | | `5b08628a-7` | `sudo su -` 실행, 권한 `uid=0`, 처음 로그인한 사용자 `1000` |

③의 세션 `-7`을 ②에서 찾으면 접속 `-1678`이 나오고, ①에서 IP가 나온다. 즉 "`172.26.0.13`에서 `appuser`로 접속한 사람이 root로 바꿨다"가 된다.

**세션 번호**는 리눅스 커널이 로그인할 때 정하는 값이다. 그 접속에서 실행한 모든 프로그램이 물려받고, `sudo`나 `su`로 root가 되어도, 로그아웃한 뒤에 남아서 도는 프로그램에서도 바뀌지 않는다. 그래서 같은 계정으로 두 곳에서 동시에 접속해도 섞이지 않는다.

Collector는 각 로그에 위의 두 값을 붙이기만 하고, 실제로 잇는 일은 Grafana에서 조회할 때 Loki 쿼리가 한다.

## 5. 화면에서 보는 것

Grafana 대시보드 `SSH 접속 추적 (실험 010)`에는 패널이 네 개 있다.

1. **알림**: 규칙이 찾아낸 이상 접속과 감시 끊김
2. **접속 (성공, 실패)**: 누가 어느 IP에서 접속했거나 실패했는지
3. **root 전환**: `sudo`, `su`를 실행한 IP, 계정, 명령
4. **이 접속에서 한 일**: 위 표에서 세션을 누르면 그 접속의 활동이 시간순으로 나온다

4번 패널의 실제 내용 (인자 일부 생략):
```
● New session 21 of user appuser.
uid=1000  /usr/sbin/sshd > /bin/bash -c "whoami; curl ..."
uid=1000  /bin/bash > /usr/bin/whoami
uid=1000  /bin/bash > /usr/bin/curl ...                  ★CONNECT 10.0.2.2:45871
uid=0     /usr/bin/sudo > /usr/bin/bash -c "echo ..."    ★WRITE /etc/passwd
uid=0     /usr/bin/sudo > /usr/bin/su - -c "cat /etc/shadow > /dev/null"
```
`>` 왼쪽이 부모 프로그램, 오른쪽이 실행한 프로그램이다. `uid=0`은 root 권한이라는 뜻이다.

## 6. 직접 해 보기

준비물은 Docker와 Python이다. Docker에서 `/dev/kvm`을 쓸 수 있어야 하고, 메모리 약 3GB가 더 필요하다. 처음 한 번은 약 700MB를 내려받는다.

```bash
# 1. 기존 관측 스택을 띄운다. 이미 떠 있었다면 대시보드를 읽도록 Grafana만 재시작한다
docker compose -f infra/docker-compose.yml up -d
docker compose -f infra/docker-compose.yml restart grafana

# 2. 감시 대상 VM을 띄운다 (이미지가 있으면 1~2분)
python -I scripts/ebpf_lab.py vm-up

# 3. 접속해서 아무 명령이나 실행한다 (Git Bash에서는 앞에 MSYS_NO_PATHCONV=1 을 붙인다)
docker compose -f infra/ebpf/vm/docker-compose.yml exec client ssh -i /keys/id -o StrictHostKeyChecking=no appuser@vm

# 4. 화면에서 확인한다
#    http://localhost:3000/d/ssh-session

# 5. 끝나면 내린다
python -I scripts/ebpf_lab.py vm-down
```

단계별로 무엇을 치면 화면에 무엇이 나오는지는 [`TESTING-EBPF.md`](TESTING-EBPF.md)에 있다.

자동 검증은 VM이 떠 있을 때 `python -I scripts/ebpf_lab.py vm-check`(실험 009)와 `ssh-check`(실험 010)로 한다.

## 7. 확인한 결과

| 확인한 것 | 결과 |
|---|---|
| 짧게 끝나는 명령 200개의 실행, 부모, 종료 | 모두 200/200 |
| 네트워크 연결 20회에 프로그램과 목적지가 붙음 | 20/20 |
| 같은 계정으로 두 IP에서 동시 접속해 각 100개 실행 | 섞인 것 0건 |
| root 전환 뒤의 명령, 네트워크, 파일 변경 | 모두 접속한 IP로 이어짐 |
| 로그아웃 뒤에 실행된 명령 | 접속한 IP로 이어짐 |
| 거부된 접속 30회 | 30/30 |
| 일반 사용자가 넣은 가짜 접속 로그 | 수집되지 않음 |

## 8. 아직 안 되는 것

운영 서버에 그대로 쓸 수 있는 상태가 아니다.

- **추적에서 벗어날 수 있다.** `systemd-run --user`는 일반 사용자도 쓸 수 있고, 이렇게 실행하면 명령은 기록되지만 어느 IP에서 했는지는 끊긴다.
- **root는 기록을 위조할 수 있다.** 세션 번호를 바꾸거나 가짜 로그를 넣을 수 있다.
- **알림이 사람에게 가지는 않는다.** 로컬 수신기까지만 보내고 대시보드에 표시한다. 메신저나 메일은 연결하지 않았다.
- **비밀번호 로그인 실패는 일부만 보인다.** 틀린 횟수가 아니라 실패로 끝난 접속만 센다. 접속마다 6번을 꽉 채워 틀리면 하나도 보이지 않아서, 이렇게 대입하는 공격은 지금 규칙으로 잡지 못한다([실험 008](experiments/008-loki-vs-elastic.md)).
- **셸 안에서 `echo`로 `~/.ssh/authorized_keys`나 systemd 서비스 파일을 쓰면 기록이 남지 않는다.** 지금 감시하는 경로에 들어 있지 않다.
- **파일을 읽은 것은 따로 감시하지 않는다.** `cat /etc/shadow`처럼 명령으로 드러나는 경우만 보인다.
- **양이 많다.** 실험 009에서 접속 한 번에 이벤트 77건이 생겼고, 그중 51건은 로그인 안내문을 만드는 스크립트였다. 화면에서만 걸러 낸다.
- **유실과 중복을 확인하지 않았다.** 부하가 크거나 Collector가 재시작할 때의 동작은 실험 007에서 다룬다.
- **앱의 trace와는 이어지지 않는다.**
