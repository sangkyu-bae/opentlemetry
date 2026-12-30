# eBPF 서버 감시 테스트 가이드

VM에 직접 SSH로 접속해서 명령을 치고, 그 내용이 Grafana에 어떻게 나오는지 확인하는 방법입니다.

> 무엇을 만들었고 어떻게 동작하는지는 [`EBPF-SSH-TRACKING.md`](EBPF-SSH-TRACKING.md)에 있습니다.
> 앱의 trace를 테스트하려면 [`TESTING.md`](TESTING.md)나 [`TESTING-COMPOSE.md`](TESTING-COMPOSE.md)를 보세요.

이 문서의 테스트와 쿼리는 2026-12-26에 직접 실행해서 확인했습니다. Grafana 재시작만은 쓰던 컨테이너 대신 같은 설정으로 새로 띄운 Grafana에서 확인했습니다.

---

## 1. 준비

필요한 것
- Docker (컨테이너에서 `/dev/kvm`을 쓸 수 있어야 합니다)
- Python 3
- 여유 메모리 약 4GB (VM 이 3GB 를 쓸 수 있다)
- 첫 실행 때만 다운로드 약 700MB

아래 명령은 모두 프로젝트 폴더에서 **PowerShell**로 실행합니다. Git Bash에서는 `docker compose ... exec` 명령 앞에 `MSYS_NO_PATHCONV=1`을 붙이세요.

```powershell
# 1. 관측 스택
docker compose -f infra/docker-compose.yml up -d

# 2. 처음 한 번만: 이미 떠 있던 Grafana는 재시작해야 새 대시보드와 알림 규칙을 읽습니다
docker compose -f infra/docker-compose.yml restart grafana

# 3. 감시 대상 VM (이미지가 있으면 1~2분)
python -I scripts/ebpf_lab.py vm-up
```

PC를 재부팅한 뒤 VM이 `/dev/kvm`이 없다며 뜨지 않으면, WSL의 Ubuntu를 한 번 켜세요(`wsl -d Ubuntu`). KVM 모듈이 그때 올라왔습니다. 그다음 `vm-up`을 다시 실행하면 바뀐 주소도 함께 고쳐집니다.

PC가 절전했다 깨면 VM 시계가 그만큼 늦습니다. 로그가 과거 시각으로 적혀서 최근 구간에 보이지 않습니다. VM 안에서 `sudo date -u -s "2026-12-30 01:43:00"`처럼 지금 UTC 시각을 넣으면 됩니다.

`VM 준비 완료`가 나오면 대시보드를 엽니다. 최근 15분을 5초마다 새로 읽는 주소입니다.

**http://localhost:3000/d/ssh-session?from=now-15m&to=now&refresh=5s**

### 화면 구성

| 위치 | 패널 | 내용 |
|---|---|---|
| 맨 위 | 알림 | 자동으로 찾아낸 이상 접속과 감시 끊김 (실험 011) |
| 왼쪽 가운데 | 접속 (성공, 실패) | 누가 어느 IP에서 접속했는지. `accepted`는 성공, `failed`는 실패 |
| 오른쪽 가운데 | root 전환 | `sudo`, `su`를 실행한 IP와 명령 |
| 아래 | 이 접속에서 한 일 | 위 표에서 **파란 세션 번호를 누르면** 그 접속의 활동이 나옴 |

아래 패널의 한 줄은 이렇게 읽습니다.
```
18:00:50.906  uid=0   /usr/bin/sudo  >  /usr/bin/bash -c "echo ..."   ★WRITE /etc/passwd
시각          0=root  실행시킨 쪽       실제로 실행된 것                 건드린 파일
```

---

## 2. 직접 해 보기

VM은 일회용입니다. 안에서 무엇을 망가뜨려도 [다시 만들면](#5-처음부터-다시-하기--끝내기) 됩니다.

> **주의**
> - VM에서 인터넷은 실제로 연결됩니다. 다른 서버를 공격하는 명령은 실행하지 마세요.
> - 명령어 인자는 Loki와 `infra/otel-collector/data/logs.jsonl`에 그대로 저장됩니다. 진짜 비밀번호나 키를 넣지 마세요.

### 테스트 1. 접속 실패

```powershell
docker compose -f infra/ebpf/vm/docker-compose.yml exec client ssh -i /keys/id -o StrictHostKeyChecking=no hacker@vm
```

- 터미널: `Permission denied (publickey)`가 나오면 정상입니다.
- 화면: "접속" 표에 `failed`, 계정 `hacker`인 줄이 생깁니다.

### 테스트 2. 접속해서 명령 실행

```powershell
docker compose -f infra/ebpf/vm/docker-compose.yml exec client ssh -i /keys/id -o StrictHostKeyChecking=no appuser@vm
```

프롬프트가 `appuser@target-vm`으로 바뀌면 VM 안입니다. 한 줄씩 실행합니다.
```bash
whoami
ls /home
curl -sI https://example.com
```

화면: "접속" 표에 `accepted` 줄이 생깁니다. 세션 번호를 누르면 아래에 나옵니다.
```
uid=1000  /bin/bash > /usr/bin/whoami
uid=1000  /bin/bash > /usr/bin/ls --color=auto /home
uid=1000  /bin/bash > /usr/bin/curl -sI https://example.com
uid=1000  /bin/bash > /usr/bin/curl -sI https://example.com   ★CONNECT 172.66.147.243:443
```

### 테스트 3. root로 바꿔서 파일 고치기

테스트 2의 접속에서 이어서 실행합니다.
```bash
sudo su -
echo "# my-test" >> /etc/passwd
cat /etc/shadow > /dev/null
exit
```

화면: "root 전환" 표에 접속한 IP가 나오고, 아래 패널에서는 `uid`가 1000에서 0으로 바뀝니다.
```
uid=0  /bin/bash > /usr/bin/sudo su -
uid=0  /usr/bin/sudo > /usr/bin/su -
uid=0  /usr/bin/su > /bin/bash                    ★WRITE /etc/passwd
uid=0  /bin/bash > /usr/bin/cat /etc/shadow
```

### 테스트 4. 로그아웃한 뒤에도 추적되는지

```bash
nohup sh -c 'sleep 20; touch /tmp/after-logout' >/dev/null 2>&1 &
exit
```

화면: 접속이 끝나고 약 20초 뒤, **같은 세션**에 `touch /tmp/after-logout`이 추가됩니다.

### 테스트 5. 추적 피해 보기 (알려진 한계)

다시 접속해서 실행합니다.
```bash
systemd-run --user --quiet touch /tmp/hidden
```

화면: 내 세션에는 `systemd-run --user --quiet touch /tmp/hidden`을 실행한 줄만 있습니다. 실제로 실행된 `touch`는 **다른 세션 번호**로 기록되어 접속 IP와 이어지지 않습니다. 이유는 [실험 010의 한계](experiments/010-ssh-session.md#한계-접속에서-벗어나는-방법)에 있습니다.

### 테스트 6. 다른 IP에서 동시에 접속

테스트 2의 접속을 유지한 채 PowerShell을 하나 더 열고, `client` 대신 `vm` 컨테이너에서 접속합니다.
```powershell
docker compose -f infra/ebpf/vm/docker-compose.yml exec vm ssh -i /keys/id -o StrictHostKeyChecking=no appuser@vm
```

화면: 같은 `appuser`인데 IP가 다른 줄이 따로 생기고, 양쪽에서 친 명령이 섞이지 않습니다. 각 컨테이너의 IP는 이렇게 확인합니다.
```powershell
docker compose -f infra/ebpf/vm/docker-compose.yml exec client hostname -i
docker compose -f infra/ebpf/vm/docker-compose.yml exec vm hostname -i
```

### 테스트 7. 여러 번 실패한 뒤 성공해서 알림 받기

3번 실패한 다음 같은 곳에서 접속합니다.
```powershell
docker compose -f infra/ebpf/vm/docker-compose.yml exec client sh -c "for i in 1 2 3; do ssh -i /keys/id -o StrictHostKeyChecking=no root@vm true; done; ssh -i /keys/id -o StrictHostKeyChecking=no appuser@vm hostname"
```

- 터미널: `Permission denied`가 3번 나오고 `target-vm`이 나옵니다.
- 화면: 15초 안에 "알림" 패널에 `<client의 IP> 에서 3번 실패한 뒤 appuser 계정으로 target-vm 접속에 성공`이 나옵니다. 실패 횟수는 최근 10분을 세므로 앞에서 한 테스트 1의 실패도 합쳐집니다.
- 같은 IP에서 곧바로 다시 해도 알림은 또 오지 않습니다. 2분쯤 접속이 없어서 규칙이 꺼진 뒤에 다시 하면 옵니다.

### 테스트 8. 감시를 꺼 보기

VM에 접속해서 수집기를 멈춥니다. 공격자가 root를 얻으면 할 수 있는 일입니다.
```bash
sudo systemctl stop otelcol
```

화면: 이때부터 무엇을 해도 화면에 나오지 않습니다. 약 2분 뒤 "알림" 패널에 `target-vm 의 감시 로그가 2분 넘게 오지 않음`이 나옵니다. 확인했으면 다시 켭니다.
```bash
sudo systemctl start otelcol
```

---

## 3. 쿼리로 찾아보기

대시보드에 없는 질문은 Grafana의 Explore에서 데이터 소스를 **Loki**, Type을 **Instant**로 두고 실행합니다.

**접속에 3번 이상 실패하다가 결국 성공한 IP** (테스트 1을 세 번 이상 하고 테스트 2를 하면 나옵니다)
```logql
(sum by (client_address) (count_over_time({service_name="os-login"} | app_login_event="failed" [1h])) >= 3)
and on (client_address)
sum by (client_address) (count_over_time({service_name="os-login"} | app_login_event="accepted" [1h]))
```

**중요 파일을 고친 접속의 IP와 계정**
```logql
sum by (app_session_id, file_path) (count_over_time({service_name="tetragon"} | app_ebpf_policy="file-write" [1h]))
* on (app_session_id) group_left (app_ssh_connection_id)
  (max by (app_session_id, app_ssh_connection_id) (count_over_time({service_name="os-login"} | app_login_event="session" [1h])) > bool 0)
* on (app_ssh_connection_id) group_left (client_address, user_name)
  (max by (app_ssh_connection_id, client_address, user_name) (count_over_time({service_name="os-login"} | app_login_event="accepted" [1h])) > bool 0)
```

**밖으로 연결한 프로그램과 목적지**
```logql
sum by (process_executable_path, destination_address, destination_port) (count_over_time({service_name="tetragon"} | app_ebpf_policy="tcp-connect" | app_session_id!="" [1h]))
```

---

## 4. 자동 검증

VM이 떠 있을 때 실행합니다. 스크립트가 직접 접속해서 위와 비슷한 일을 하고, Loki에 맞게 들어왔는지 판정합니다.

| 명령 | 확인하는 것 | 통과 기준 |
|---|---|---|
| `python -I scripts/ebpf_lab.py vm-check` | 부모 프로세스, 종료, 네트워크, 파일, root 전환 (실험 009) | 7개 모두 ✅ |
| `python -I scripts/ebpf_lab.py ssh-check` | 접속 IP와 명령 잇기, 동시 접속, 위조 방지 (실험 010) | 8개 모두 ✅ |
| `python -I scripts/ebpf_lab.py alert-check` | 여러 번 실패한 뒤 성공한 IP만 알리는지 (실험 011, 약 1분) | 6개 모두 ✅ |

자동 검증도 VM에 접속하므로 대시보드에 `m`으로 시작하는 표식이 붙은 명령과 `failed` 접속이 많이 생깁니다. 직접 테스트할 때와 섞이지 않게 따로 실행하세요.

---

## 5. 처음부터 다시 하기 / 끝내기

```powershell
python -I scripts/ebpf_lab.py vm-down    # VM과 SSH 키 삭제
python -I scripts/ebpf_lab.py vm-up      # 새 VM. 끝내려면 실행하지 않음
```

`vm-down`을 해도 이미 모은 로그는 Loki에 남습니다. VM을 내리면 "감시 로그가 끊김" 규칙이 최대 1시간 동안 켜져 있습니다. 실제로 끊긴 것이 맞고, 알림을 받는 컨테이너도 함께 내려가므로 무시하면 됩니다. VM은 메모리를 3GB 넘게 쓸 수 있으므로 끝나면 내리세요.

---

## 6. 헷갈리기 쉬운 것과 문제 해결

| 증상 | 원인 / 확인 |
|---|---|
| 치지 않은 명령(`groups`, `lesspipe`, `dircolors` 등)이 나옴 | 정상. 접속하거나 root로 바꿀 때 셸이 자동으로 실행함 |
| `echo`, `cd`가 안 나옴 | 정상. 셸 내장 명령은 별도 프로그램을 실행하지 않음. `echo`로 감시 대상 파일을 고치면 `★WRITE`로 나옴 |
| 파일을 고쳤는데 `★WRITE`가 없음 | `/etc/passwd`, `/etc/shadow`, `/etc/sudoers`, `/etc/ssh/`로 시작하는 경로만 감시함. 대상은 `infra/ebpf/policies/file-write.yaml`에 있음 |
| 아래 패널에 내가 하지 않은 일이 섞여 나옴 | 세션을 고르지 않은 상태. 위 표에서 세션 번호를 누름 |
| "명령", "계정" 칸이 잘림 | 브라우저 창을 넓힘 |
| `appuser`로 접속해도 `Permission denied`이고, 위에 `Identity file C:/Program Files/Git/keys/id not accessible`이 나옴 | Git Bash가 `/keys/id`를 Windows 경로로 바꾼 것. 명령 앞에 `MSYS_NO_PATHCONV=1`을 붙이거나 PowerShell에서 실행 |
| 대시보드를 찾을 수 없다고 나옴 | Grafana가 새 대시보드를 읽지 않은 상태. `docker compose -f infra/docker-compose.yml restart grafana` |
| 알림이 오지 않음 | `alert-check`가 규칙이 없다고 하면 Grafana를 재시작. 규칙이 있으면 Grafana의 Alerting → Alert rules → `서버 감시` 폴더에서 상태를 확인 |
| 같은 알림이 두 번씩 옴 | 같은 규칙을 읽은 Grafana가 두 개 떠 있음 |
| 여러 줄을 붙여 넣으면 `sudo su -` 뒤의 명령이 일부 실행되지 않음 | `sudo`가 뒤의 입력을 먼저 가져갈 수 있음. 한 줄씩 실행 |
| `vm-up`이 4분 안에 끝나지 않음 | `docker compose -f infra/ebpf/vm/docker-compose.yml logs vm`으로 부팅 로그 확인 |
