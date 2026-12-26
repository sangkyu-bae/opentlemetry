# 009. eBPF로 서버에서 일어난 일을 화면까지 보내기

- 상태: **완료.** Docker Desktop에서는 1단계(프로세스 실행)만 되고, 진짜 VM에서는 1~3단계(프로세스, 네트워크와 파일, SSH와 root 전환)가 모두 된다
- 실행일: 2026-12-25 ~ 2026-12-26
- 환경: Docker Desktop(WSL2) 커널 6.18 / Tetragon v1.8.0 / Collector contrib 0.167.0 / Loki 3.6.24 / Grafana 13.0.16
- 상위 계획: [`SECURITY-OBSERVABILITY.md`](../SECURITY-OBSERVABILITY.md)
- 재현 (컨테이너): `python -I scripts/ebpf_lab.py up` → `python -I scripts/ebpf_lab.py check` → `python -I scripts/ebpf_lab.py down`
- 재현 (VM): `python -I scripts/ebpf_lab.py vm-up` → `python -I scripts/ebpf_lab.py vm-check` → `python -I scripts/ebpf_lab.py vm-down` (`/dev/kvm` 필요, 첫 빌드 때 약 700MB 다운로드)
  (기존 인프라가 떠 있어야 한다. Tetragon은 privileged로 실행되므로 끝나면 내린다)

## 배경

Java Agent는 JVM 안에서 일어난 일만 본다. 누군가 서버에 들어와서 `curl`을 실행해도 trace에는 아무것도 남지 않는다.
eBPF 도구가 커널에서 감지한 이벤트를 지금의 관측 스택(Collector → Loki → Grafana)에 태울 수 있는지 확인한다.

## 구조

```mermaid
flowchart LR
    subgraph vm["Docker Desktop의 리눅스 커널 (모든 컨테이너가 공유)"]
        target["target-server<br/>ubuntu 24.04"]
        other["다른 컨테이너들"]
        tetragon["Tetragon<br/>(privileged)"]
        target & other -.->|커널 이벤트| tetragon
    end
    tetragon -->|"target-server 것만<br/>JSON 파일"| agent["Collector (신규)<br/>file_log"]
    agent -->|OTLP| gw["기존 Collector"]
    gw --> loki[(Loki)] --> grafana[Grafana]
```

- 기존 스택과 분리된 compose 프로젝트(`otel-lab-ebpf`)로 띄운다. 기존 Collector의 설정은 바꾸지 않고, 새 Collector가 파일을 읽어 OTLP로 넘긴다.
- Tetragon은 모든 컨테이너의 이벤트를 감지한다. 다른 컨테이너의 명령어 인자가 저장되지 않도록 `container_id`로 걸러서 내보낸다.

## 1단계 가설

| # | 가설 |
|---|---|
| B1 | Docker Desktop(WSL2)에서 Tetragon이 뜨고 `process_exec` 이벤트를 만든다 |
| B2 | target-server에서 실행한 명령이 실행 파일, 인자, 부모 프로세스와 함께 Loki에 들어온다 |
| B3 | `container_id` allowlist를 쓰면 다른 컨테이너의 이벤트는 저장되지 않는다. 단, Tetragon 자체는 감지한다 |
| B4 | 아주 짧게 끝나는 프로세스도 빠지지 않는다. 200개를 연달아 실행하면 200건이 들어온다 |
| B5 | 셸 내장 명령(`echo`, `cd`)은 새 프로세스를 만들지 않으므로 `process_exec`에 나오지 않는다 |

## 2단계 가설 (네트워크)

`tcp_connect` 커널 함수에 `TracingPolicy`를 걸고 target-server에서 외부로 연결한다.

| # | 가설 |
|---|---|
| C1 | 연결을 시도하면 `process_kprobe` 이벤트가 목적지 IP, 포트와 함께 나온다 |
| C2 | 그 이벤트에 어떤 프로세스(`curl`)가 했는지가 정확히 붙는다 |
| C3 | 1단계에서 본 문제(커널 쪽 프로세스 표가 비어 있음) 때문에 Docker Desktop에서는 C1 또는 C2가 실패한다 |

이벤트가 없을 때 원인을 가르기 위해 훅의 실행 횟수(`tetra debug progs`)를 함께 본다. 훅이 실행됐는데 이벤트가 없으면, 감지는 했지만 버려진 것이다.

## 1단계 결과

target-server에서 실행한 명령이 Grafana에 보인다. 마지막 명령을 실행하고 1.3초 뒤에 모두 조회됐다.

Grafana Explore(Loki)에서 쓴 쿼리:
```
{service_name="tetragon"} | app_ebpf_event="process_exec"
  | line_format "uid={{.process_user_id}}  {{.process_executable_path}} {{.app_ebpf_arguments}}   (pid={{.process_pid}}, ppid={{.process_parent_pid}})"
```
화면에 나온 내용:
```
17:59:18.390  uid=0  /usr/bin/ls -la /root   (pid=13354, ppid=13343)
17:59:18.384  uid=0  /usr/bin/curl -s http://loki:3100/ready   (pid=13352, ppid=13343)
17:59:18.383  uid=0  /usr/bin/cat /etc/passwd   (pid=13351, ppid=13343)
17:59:18.381  uid=0  /usr/bin/id    (pid=13350, ppid=13343)
```

### 기본 설정에서 나온 문제

처음에는 Tetragon 공식 실행 방법 그대로 띄웠다. 이벤트는 모두 들어왔지만 부모 프로세스 정보가 잘못됐다.

`bash` 하나가 실행한 `/bin/true` 200건의 부모:

| 기록된 부모 | 건수 |
|---|---|
| 비어 있음 | 194 |
| `/pause` (다른 컨테이너의 프로세스) | 3 |
| `/usr/sbin/nginx` (다른 컨테이너의 프로세스) | 3 |
| `bash` (정답) | **0** |

부모가 비어 있는 이벤트는 수집도 약 28초 늦었다. 부모 이름이 있는 이벤트는 0.02~4초였다.

**원인: Docker Desktop의 `--pid=host`는 최상위 PID 네임스페이스가 아니다.** 같은 `sleep` 프로세스를 도커의 host 네임스페이스는 72555번, eBPF는 14015번으로 봤다.
Tetragon도 시작할 때 `inode mismatch: procfs does not appear to be host procfs` 경고를 남긴다.

1. Tetragon은 시작할 때 `/proc`을 읽어 이미 떠 있는 프로세스 목록을 만든다. 이 목록의 PID가 eBPF가 보는 PID와 다르다.
2. 번호가 우연히 겹치면 엉뚱한 프로세스가 부모로 붙는다. `/proc`을 읽지 못하게 하자 틀린 부모가 0건이 됐다.
3. 겹치지 않으면 부모를 찾지 못한다. `/proc`을 읽지 못하게 한 상태에서 커널 쪽 프로세스 표(`execve_map`)를 덤프하면 0번 항목 하나만 있었다. 그 뒤에 생긴 `bash → true` 관계도 이어지지 않았다. 부모가 표에 없으면 자식도 등록되지 않기 때문으로 보인다(Tetragon 소스로 확인하지는 않음).
4. 부모를 찾으려고 2초 간격으로 15번 재시도하는 기본값 때문에 약 30초가 늦어진다.

### 조치

| 조치 | 효과 |
|---|---|
| Tetragon에 PID 디렉터리를 뺀 procfs만 보여줌 | 틀린 부모 이름 6건 → 0건 |
| 이벤트 캐시 재시도를 1초 × 2회로 줄임 | 전체 조회까지 28.7초 → 1.3초 |
| `parent_exec_id`를 풀어 `process.parent_pid`로 저장 | 부모 PID가 실제 `bash`와 200/200건 일치 |

부모 **이름**은 여전히 비어 있다. 부모 **PID**로 부모의 실행 이벤트를 찾아 이을 수 있다. PID는 재사용되므로 시간 범위를 함께 봐야 한다.

## 2단계 결과 (네트워크)

target-server에서 `curl`로 연결을 20번 시도했다. 원본은 필터를 거치지 않는 `tetra getevents`에서, 내보낸 것은 JSON 파일에서 셌다.

| 설정 | 원본 이벤트 | 목적지 IP, 포트 | 실행 파일 이름, 컨테이너 ID | 파일로 내보냄(화면까지 감) |
|---|---|---|---|---|
| procfs 우회 | 20/20 | 정확 | **0/20** | **0/20** |
| 공식 기본 설정 | 20/20 | 정확 | **1/20** | **1/20** |

- **커널은 빠짐없이 감지한다.** 문제는 이벤트에 PID만 있고 누구인지가 없다는 것이다. 1단계와 같은 원인(커널 쪽 프로세스 표가 비어 있음)으로 보인다.
- 컨테이너 ID가 비어 있어서 `container_id` 필터가 이 이벤트를 버린다. 그래서 화면까지 가지 않는다.
- 기본 설정에서 이름이 붙은 1건은 `nginx`의 PID와 우연히 겹친 것이다. 부모가 `/usr/sbin/nginx`로 잘못 기록됐다.
- 20건 모두 PID로 `process_exec` 이벤트와 이으면 `curl`이 나온다. 뒤에서 이어 붙이는 방법은 있지만, 컨테이너 필터를 쓰려면 필터를 풀어 다른 컨테이너의 이벤트까지 저장해야 한다.

처음 시험할 때 Tetragon이 바로 종료됐다. 1단계의 우회 설정이 `/proc/kallsyms`까지 가려서 정책을 검증하지 못한 것이 원인이었다. PID 디렉터리만 숨기도록 고쳤고, 1단계 검증을 다시 통과했다.

### WSL Ubuntu에서도 같은가

WSL의 `Ubuntu` 배포판도 대안이 되지 않는다. Tetragon을 직접 실행한 것은 아니고 네임스페이스로 판단했다.

| 환경 | PID 네임스페이스 | 커널 |
|---|---|---|
| 최상위(Tetragon이 기대하는 값) | `4026531836` | - |
| Docker Desktop의 `--pid=host` | `4026532291` | 6.18.33.2 WSL2 |
| WSL `Ubuntu` | `4026538291` | 같음 |

WSL2의 배포판은 커널 하나를 함께 쓰고 각자 다른 PID 네임스페이스에서 돈다. 최상위 네임스페이스를 가지려면 커널이 따로 있는 VM이 필요하다.

## VM에서 다시 확인

컨테이너 안에 KVM VM(Ubuntu 24.04, 2 vCPU, 2GB)을 띄우고, VM 안에 Tetragon과 Collector를 systemd 서비스로 설치한다. 실제 서버에 수집기를 설치하는 것과 같은 모양이다.

```mermaid
flowchart LR
    subgraph c["컨테이너 (QEMU + KVM, privileged 아님)"]
        subgraph vm["target-vm: 자체 커널, 최상위 PID 네임스페이스"]
            ssh["sshd → bash → sudo → su"] -.->|커널 이벤트| tg["Tetragon<br/>+ 정책 2개"]
            tg -->|JSON 파일| col["Collector"]
        end
    end
    col -->|OTLP| gw["기존 Collector"] --> loki[(Loki)] --> grafana[Grafana]
```

모든 명령은 일반 사용자(`appuser`)로 SSH 접속해서 실행한다. procfs 우회와 컨테이너 필터는 쓰지 않는다.

| # | 가설 |
|---|---|
| V1 | VM은 최상위 PID 네임스페이스라서 `inode mismatch` 경고가 없다 |
| V2 | 부모 이름이 모두 정확하다 (200/200) |
| V3 | 종료 이벤트가 모두 나온다 (200/200) |
| V4 | 네트워크 연결에 실행 파일과 목적지가 함께 나온다 (20/20) |
| V5 | 셸 내장 `echo`로 `/etc/passwd`에 쓴 것도 파일 정책으로 보인다 |
| V6 | root로 실행한 명령에서 부모를 따라 올라가면 `sshd`에 닿는다 |
| V7 | root로 바뀐 뒤에도 처음 로그인한 사용자(`auid`)가 남는다 |

### VM 결과

| 확인한 것 | Docker Desktop | VM (커널 6.8.0-155) |
|---|---|---|
| 부모 프로세스 이름 | 0/200 | **200/200** |
| 종료 이벤트 | 0 | **200/200** |
| 네트워크 연결에 실행 파일이 붙음 | 0/20 | **20/20** |
| 파일 쓰기 감지 | 시험 안 함 | **됨** (셸 내장 `echo` 포함) |
| 조회되기까지 | 약 1~2초 | 1초 미만 |

SSH로 한 번 접속해서 여러 작업을 했을 때 Grafana에 보이는 내용이다 (로그인 안내문 이벤트는 쿼리로 제외).
```
17:04:49.238  uid=1000  /usr/sbin/sshd > /bin/bash -c "whoami; ..."
17:04:49.245  uid=1000  /bin/bash > /usr/bin/whoami
17:04:50.257  uid=1000  /bin/bash > /usr/bin/curl -s -m 2 http://10.0.2.2:45871/
17:04:50.266  uid=1000  /bin/bash > /usr/bin/curl ...        ★CONNECT 10.0.2.2:45871
17:04:51.275  uid=0     /bin/bash > /usr/bin/sudo bash -c "echo "# demo" >> /etc/passwd"
17:04:51.285  uid=0     /usr/bin/sudo > /usr/bin/bash -c ...  ★WRITE /etc/passwd
17:04:52.292  uid=0     /bin/bash > /usr/bin/sudo su - -c "cat /etc/shadow > /dev/null"
```

root로 실행한 명령에서 부모를 따라 올라간 결과:
```
systemd → sshd → sshd → sshd → bash(uid=1000) → sudo(uid=0) → su(uid=0) → bash(uid=0) → true(uid=0)
```
마지막 `true`는 `uid=0`이지만 `auid`는 1000이다. root로 바뀐 뒤에도 누가 접속했는지 알 수 있다.

자원 사용량(VM 안, 잠깐 측정): Tetragon 약 107MiB, Collector 약 224MiB.

## 가설 판정

| # | 판정 | 근거 |
|---|---|---|
| B1 | ✅ 맞음 | WSL2 커널 6.18에서 Tetragon v1.8.0이 뜨고 `process_exec`이 나왔다 |
| B2 | ⚠️ 일부만 | 실행 파일, 인자, UID는 정확하다. 부모는 PID만 정확하고 이름은 나오지 않는다 |
| B3 | ✅ 맞음 | Loki에 다른 컨테이너 이벤트 0건. 필터가 없는 `tetra getevents`에서는 다른 컨테이너의 명령이 보였다 |
| B4 | ✅ 맞음 | 200개 중 200개, 중복 0건 |
| B5 | ✅ 맞음 | `/bin/echo`는 1건, 셸 내장 `echo`는 0건 |
| C1 | ✅ 맞음 | 원본 스트림에 20/20건, 목적지 IP와 포트가 정확하다 |
| C2 | ❌ 틀림 | 실행 파일과 컨테이너가 비어 있다 |
| C3 | ✅ 맞음 (C2 실패) | 훅은 실행되고 이벤트도 나오지만 주체를 알 수 없다 |
| V1~V7 | ✅ 모두 맞음 | 위 "VM 결과". 부모는 이름뿐 아니라 고유 ID(`exec_id`)로도 대조했다 |

예상하지 못한 것
- Docker Desktop에서는 종료 이벤트(`process_exit`)가 거의 나오지 않는다. 기본 설정에서는 부모가 잘못 붙은 6건만, 조치 후에는 0건이었다.
- SSH 접속 한 번에 이벤트가 77건 생겼다. 그중 51건은 로그인 안내문(motd)을 만드는 스크립트였다. `uid=0`에 로그인 사용자까지 붙어 있어서 실제 root 작업과 섞여 보인다.

## 결론 / 설계 원칙

1. **eBPF 이벤트는 지금의 스택에 그대로 태울 수 있다.** `Tetragon → JSON 파일 → Collector file_log → Loki → Grafana`로 이어지고, 기존 Collector 설정은 바꾸지 않았다.
2. **"이벤트가 들어온다"와 "내용이 맞다"는 따로 확인한다.** 이번에도 건수만 봤다면 200/200으로 통과였지만, 부모 정보는 한 건도 맞지 않았다.
3. **eBPF 감지는 커널이 따로 있는 VM이나 실제 서버에서 검증한다.** Docker Desktop과 WSL 배포판은 PID 네임스페이스가 최상위가 아니라서 "누가 했는지"가 빠진다. 같은 버전의 Tetragon이 VM에서는 우회 설정 없이 모두 정확했다. 시작 로그에 `inode mismatch` 경고가 있으면 그 결과의 프로세스 관계는 믿지 않는다.
4. **Tetragon은 커널을 공유하는 모든 컨테이너를 본다.** 내보낼 대상을 정하지 않으면 다른 서비스의 명령어 인자까지 저장된다. 대상이 비어 있으면 아무것도 내보내지 않게 했다.
5. **셸 내장 명령은 실행 이벤트로 잡히지 않는다.** `echo 내용 > 파일`로 파일을 바꾼 것은 `process_exec`만으로 알 수 없다. 중요한 파일은 `TracingPolicy`로 쓰기를 직접 감시한다.
6. **"누가"는 `uid`가 아니라 `auid`로 본다.** `sudo`나 `su`를 거치면 `uid`는 0이 되지만 `auid`는 처음 로그인한 사용자로 남는다.
7. **운영에 쓰려면 노이즈부터 줄여야 한다.** 접속 한 번에 77건이 생긴다. 화면에서 거르는 대신 Tetragon의 내보내기 필터로 줄이는 방법을 확인해야 한다(미검증).

## 미검증 / 다음 단계

- **접속한 곳의 IP는 나오지 않는다.** eBPF 이벤트로는 어떤 계정이 무엇을 했는지까지만 안다. 접속 IP는 `sshd` 로그에 있다. [실험 010](010-ssh-session.md)에서 합쳤다.
- 파일 정책은 쓰기만 본다. `/etc/shadow`를 읽은 것은 `cat` 실행으로만 보였다. 읽기까지 감시하면 양이 얼마나 늘어나는지 확인이 필요하다.
- 파일 쓰기는 `security_file_permission` 하나만 감시한다. `mmap`이나 `truncate`로 바꾸는 경우는 잡지 못할 수 있다.
- Collector는 읽은 위치를 저장하지 않는다. 재시작하면 파일을 처음부터 다시 읽는다 (실험 007에서 다룸).
- 부하가 큰 상황에서의 유실과 CPU 사용량은 확인하지 않았다.
- 커널 6.8과 6.18에서만 실행했다. 오래된 커널에서는 동작하지 않을 수 있다.
