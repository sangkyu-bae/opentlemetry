"""실험 009, 010, 011: eBPF(Tetragon) 이벤트와 sshd 로그가 Loki 까지 도착하고 알림이 오는지 확인하는 스크립트 (stdlib only).

사전 조건: docker compose -f infra/docker-compose.yml up -d

사용법
  python -I scripts/ebpf_lab.py up      # target-server → Tetragon → Collector 순서로 기동
  python -I scripts/ebpf_lab.py check   # target-server 에서 명령을 실행하고 Loki 에서 확인 (1분 이내)
  python -I scripts/ebpf_lab.py down    # 실험용 컨테이너와 볼륨 삭제 (기존 스택은 그대로 둔다)

  python -I scripts/ebpf_lab.py vm-up      # 진짜 VM(KVM)에서 같은 실험. /dev/kvm 필요, 첫 빌드 때 약 700MB 다운로드
  python -I scripts/ebpf_lab.py vm-check   # SSH 로 접속해 명령, 네트워크, 파일, root 전환을 실행하고 Loki 에서 확인
  python -I scripts/ebpf_lab.py ssh-check  # 실험 010: 두 IP 에서 동시에 접속해 "어디서 온 누가 무엇을" 이 이어지는지 확인
  python -I scripts/ebpf_lab.py alert-check  # 실험 011: 여러 번 실패한 IP 가 성공하면 알림이 오는지 확인 (약 1분)
  python -I scripts/ebpf_lab.py vm-down

check 는 실행마다 고유한 표식(marker)을 명령어 인자에 넣고, Loki 에서 그 표식으로 찾는다.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose", "-f", str(ROOT / "infra/ebpf/docker-compose.yml")]
VM_COMPOSE = ["docker", "compose", "-f", str(ROOT / "infra/ebpf/vm/docker-compose.yml")]
ROOT_PID_NS = "pid:[4026531836]"  # 커널이 정한 최상위 PID 네임스페이스 번호
LOKI = "http://localhost:3100"
GRAFANA = os.environ.get("GRAFANA_URL", "http://localhost:3000")
BURST = 200
WAIT_SEC = 40


def run(cmd: list[str], *, env: dict | None = None, stdin: str | None = None, check: bool = True) -> str:
    p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env={**os.environ, **(env or {})})
    if check and p.returncode != 0:
        raise SystemExit(f"실패: {' '.join(cmd)}\n{p.stderr.strip()}")
    return p.stdout.strip()


def container(service: str) -> str:
    cid = run([*COMPOSE, "ps", "-q", "--no-trunc", service])
    if not cid:
        raise SystemExit(f"{service} 컨테이너가 없습니다. 먼저 up 을 실행하세요.")
    return cid


def loki_lines(query: str, start_ns: int) -> list[tuple[int, dict, str]]:
    """(이벤트 시각 ns, 라벨과 structured metadata, 본문) 목록"""
    qs = urllib.parse.urlencode({"query": query, "start": start_ns, "end": time.time_ns() + 10**10, "limit": 5000})
    with urllib.request.urlopen(f"{LOKI}/loki/api/v1/query_range?{qs}", timeout=10) as r:
        result = json.load(r)["data"]["result"]
    return [(int(v[0]), s["stream"], v[1]) for s in result for v in s["values"]]


def loki(query: str, start_ns: int) -> list[tuple[int, dict, dict]]:
    """본문이 JSON 인 로그 (Tetragon)"""
    return [(t, labels, json.loads(line)) for t, labels, line in loki_lines(query, start_ns)]


def up() -> None:
    run([*COMPOSE, "up", "-d", "--build", "target-server"])
    target = container("target-server")
    # Tetragon 필터에 target-server 의 컨테이너 ID 를 넣는다
    run([*COMPOSE, "up", "-d", "tetragon", "collector"], env={"TARGET_ID": target[:12]})
    print(f"target-server {target[:12]} 만 내보내도록 Tetragon 기동")
    print(run([*COMPOSE, "ps", "--format", "{{.Service}}\t{{.Status}}"]))


def down() -> None:
    run([*COMPOSE, "down", "-v"])
    print("실험용 컨테이너와 볼륨을 삭제했습니다.")


def watch_raw(tetragon: str, needle: str, hits: list[str]) -> subprocess.Popen:
    """필터가 적용되지 않는 gRPC 스트림에서 needle 이 든 이벤트만 센다. 다른 컨테이너의 내용은 출력하지 않는다."""
    p = subprocess.Popen(["docker", "exec", tetragon, "timeout", "15", "tetra", "getevents", "-o", "json"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")
    threading.Thread(target=lambda: hits.extend("x" for line in p.stdout if needle in line), daemon=True).start()
    return p


def check() -> int:
    target, tetragon = container("target-server"), container("tetragon")
    mark = f"m{uuid.uuid4().hex[:8]}"
    start = time.time_ns() - 10**9

    raw_hits: list[str] = []
    watcher = watch_raw(tetragon, f"{mark}-bystander", raw_hits)
    time.sleep(3)  # 스트림 연결 대기

    ex = ["docker", "exec", target]
    run([*ex, "whoami"])
    run([*ex, "curl", "-s", "-o", "/dev/null", f"http://loki:3100/ready?{mark}-curl"])
    run([*ex, "bash", "-c", f"for i in $(seq {BURST}); do /bin/true {mark}-burst-$i; done"])
    # 표준 입력으로 넣어야 bash 자신의 인자에 표식이 남지 않는다
    run(["docker", "exec", "-i", target, "bash"],
        stdin=f"echo {mark}-builtin > /dev/null\n/bin/echo {mark}-external > /dev/null\n")
    # 감시 대상이 아닌 컨테이너
    run(["docker", "run", "--rm", "--entrypoint", "/bin/echo", "otel-lab/ebpf-target", f"{mark}-bystander"])
    sent = time.time()

    def args_of(e: dict) -> str:
        return e["process_exec"]["process"].get("arguments", "")

    execs: list = []
    deadline, arrived = sent + WAIT_SEC, None
    while time.time() < deadline:
        execs = [x for x in loki(f'{{service_name="tetragon"}} |= "{mark}"', start) if "process_exec" in x[2]]
        got = {args_of(e) for _, _, e in execs}
        if any(f"{mark}-external" in a for a in got) and sum(f"{mark}-burst-" in a and "for i" not in a for a in got) >= BURST:
            arrived = time.time() - sent
            break
        time.sleep(1)
    time.sleep(3)  # 늦게 도착하는 이벤트(중복, 필터 누수)까지 본다
    everything = loki('{service_name="tetragon"}', start)
    execs = [x for x in everything if "process_exec" in x[2]]
    watcher.wait(timeout=20)

    def find(word: str) -> list:
        return [x for x in execs if f"{mark}-{word}" in args_of(x[2])]

    burst = Counter(args_of(e) for _, _, e in execs if args_of(e).startswith(f"{mark}-burst-"))
    foreign = {x[2][k]["process"].get("docker", "(없음)") for x in everything for k in ("process_exec", "process_exit")
               if k in x[2] and not (x[2][k]["process"].get("docker") or "-").startswith(target[:12])}
    whoami = [x for x in execs if x[2]["process_exec"]["process"]["binary"].endswith("/whoami")]
    curl = find("curl")
    # 200개를 실행한 bash 의 PID 와, 각 이벤트에 기록된 부모 PID 를 비교한다
    shell = {str(x[2]["process_exec"]["process"]["pid"]) for x in find("burst") if x[2]["process_exec"]["process"]["binary"].endswith("/bash")}
    children = [x for x in execs if args_of(x[2]).startswith(f"{mark}-burst-")]
    right_pid = sum(x[1].get("process_parent_pid") in shell for x in children)
    named = [x[2]["process_exec"].get("parent", {}).get("binary") for x in children]
    wrong_name = [n for n in named if n and not n.endswith("/bash")]
    results = [
        ("B1", "process_exec 이벤트가 Loki 에 있다", bool(execs), f"{len(execs)}건"),
        ("B2a", "whoami, curl 이 인자와 함께 보인다", bool(whoami and curl), f"whoami {len(whoami)}건, curl {len(curl)}건"),
        ("B2b", "부모 PID 가 실제 부모(bash)와 같다", len(shell) == 1 and right_pid == len(children) > 0, f"{right_pid}/{len(children)}건"),
        ("B2c", "틀린 부모 이름이 없다", not wrong_name, f"틀림 {len(wrong_name)}건, 이름 있음 {sum(map(bool, named))}건"),
        ("B3a", "다른 컨테이너 이벤트가 Loki 에 없다", not foreign and not find("bystander"), f"다른 컨테이너 ID {len(foreign)}개"),
        ("B3b", "Tetragon 자체는 다른 컨테이너도 감지한다", bool(raw_hits), f"원본 스트림에서 {len(raw_hits)}건"),
        ("B4", f"짧은 프로세스 {BURST}개가 모두 있다", len(burst) == BURST, f"고유 {len(burst)}개, 중복 {sum(burst.values()) - len(burst)}건"),
        ("B5", "외부 명령은 보이고 내장 명령은 안 보인다", bool(find("external")) and not find("builtin"),
         f"/bin/echo {len(find('external'))}건, echo(내장) {len(find('builtin'))}건"),
    ]
    print(f"marker={mark}")
    for key, what, ok, detail in results:
        print(f"{'✅' if ok else '❌'} {key} {what} ({detail})")
    print("마지막 명령 후 전부 조회되기까지: " + (f"{arrived:.1f}초" if arrived is not None else f"{WAIT_SEC}초 안에 도착하지 않음"))
    if curl:
        _, labels, _ = curl[0]
        shown = {k: v for k, v in labels.items() if k.startswith(("app_", "process_", "container_", "service_name"))}
        print("curl 이벤트 필드:", json.dumps(shown, ensure_ascii=False, indent=2))
    print(f'Grafana: http://localhost:3000/explore → Loki → {{service_name="tetragon"}} |= "{mark}"')
    return 0 if all(ok for _, _, ok, _ in results) else 1


SSH = ["ssh", "-i", "/keys/id", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
       "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=3"]


def ssh(command: str, *, check: bool = True, via: str = "vm", host: str = "127.0.0.1", user: str = "appuser") -> str:
    """via 컨테이너에서 VM 에 SSH 접속해서 명령 하나를 실행한다."""
    return run([*VM_COMPOSE, "exec", "-T", via, *SSH, "-l", user, host, command], check=check)


def collector_address() -> None:
    """VM 은 docker 의 컨테이너 이름을 찾지 못해서 주소를 적어 둔다. PC 를 재부팅하면 주소가 바뀐다."""
    cid = run(["docker", "compose", "-f", str(ROOT / "infra/docker-compose.yml"), "ps", "-q", "otel-collector"])
    ip = run(["docker", "inspect", "-f", '{{(index .NetworkSettings.Networks "otel-lab_default").IPAddress}}', cid])
    ssh(f"sudo sed -i '/ otel-collector$/d' /etc/hosts; echo '{ip} otel-collector' | sudo tee -a /etc/hosts")


def vm_up() -> None:
    run([*VM_COMPOSE, "up", "-d", "--build"])
    begin = time.time()
    while time.time() - begin < 240:
        if ssh("test -f /var/lib/ebpf-lab-ready && echo ready", check=False) == "ready":
            collector_address()
            print(f"VM 준비 완료 ({time.time() - begin:.0f}초)")
            return
        time.sleep(3)
    raise SystemExit("VM 이 4분 안에 준비되지 않았습니다. docker compose -f infra/ebpf/vm/docker-compose.yml logs vm 을 확인하세요.")


def vm_down() -> None:
    run([*VM_COMPOSE, "down", "-v"])
    print("VM 컨테이너를 삭제했습니다.")


def vm_check() -> int:
    mark, port = f"m{uuid.uuid4().hex[:8]}", 45871
    start = time.time_ns() - 10**9
    pid_ns = ssh("readlink /proc/self/ns/pid")
    mismatch = ssh("sudo journalctl -u tetragon --no-pager | grep -c 'inode mismatch' || true")

    ssh(f"for i in $(seq {BURST}); do /bin/true {mark}-burst-$i; done")
    ssh(f"for i in $(seq 20); do curl -s -m 2 -o /dev/null http://10.0.2.2:{port}/{mark}-net; done; true")
    # 셸 내장 echo 로 쓴다. 1단계에서 process_exec 으로는 볼 수 없던 경우다
    ssh(f"sudo bash -c 'echo \"# {mark}\" >> /etc/passwd'")
    ssh(f"sudo su - -c '/bin/true {mark}-root'")
    sent = time.time()

    def proc(e: dict) -> dict:
        return next(iter(v for k, v in e.items() if k.startswith("process_")))["process"]

    def select(events: list, kind: str, word: str) -> list:
        return [x for x in events if kind in x[2] and f"{mark}-{word}" in proc(x[2]).get("arguments", "")]

    def leaf(events: list, kind: str, word: str) -> list:  # 감싼 셸이 아니라 명령 자신
        return [x for x in select(events, kind, word) if proc(x[2])["binary"].rsplit("/", 1)[-1] in ("true", "curl")]

    events: list = []
    arrived = None
    while time.time() - sent < WAIT_SEC:
        events = loki('{service_name="tetragon"} | host_name="target-vm"', start)
        if leaf(events, "process_exit", "root") and len(leaf(events, "process_exit", "burst")) >= BURST:
            arrived = time.time() - sent
            break
        time.sleep(1)
    time.sleep(2)
    events = loki('{service_name="tetragon"} | host_name="target-vm"', start)

    burst = leaf(events, "process_exec", "burst")
    exits = leaf(events, "process_exit", "burst")
    parents = Counter(x[2]["process_exec"].get("parent", {}).get("binary", "(없음)") for x in burst)
    # 이름만 bash 인 다른 프로세스가 아니라, 반복문을 실행한 바로 그 bash 인지 고유 ID 로 대조한다
    shell = {proc(x[2])["exec_id"] for x in select(events, "process_exec", "burst") if "for i in" in proc(x[2])["arguments"]}
    right = sum(x[2]["process_exec"].get("parent", {}).get("exec_id") in shell for x in burst)
    net = [x for x in events if x[1].get("destination_port") == str(port)]
    net_ok = [x for x in net if x[1].get("process_executable_path", "").endswith("/curl")]
    files = [x for x in events if x[1].get("file_path") == "/etc/passwd"]
    file_ok = [x for x in files if mark in x[1].get("app_ebpf_arguments", "")]

    # root 로 실행한 명령에서 부모를 따라 올라간다
    by_id = {proc(x[2])["exec_id"]: proc(x[2]) for x in events}
    for x in events:
        parent = next(iter(v for k, v in x[2].items() if k.startswith("process_"))).get("parent")
        if parent:
            by_id.setdefault(parent["exec_id"], parent)
    root = leaf(events, "process_exec", "root")
    chain, p = [], proc(root[0][2]) if root else None
    while p and len(chain) < 15:
        chain.append(f"{p['binary'].rsplit('/', 1)[-1]}(uid={p.get('uid')})")
        p = by_id.get(p.get("parent_exec_id"))
    chain.reverse()
    who = proc(root[0][2]) if root else {}

    results = [
        ("V1", "VM 은 최상위 PID 네임스페이스다", pid_ns == ROOT_PID_NS and mismatch == "0", f"{pid_ns}, procfs 경고 {mismatch}건"),
        ("V2", "부모가 모두 명령을 실행한 그 bash 다", len(shell) == 1 and right == len(burst) == BURST, f"{right}/{BURST}건, 이름 {dict(parents)}"),
        ("V3", "종료 이벤트가 모두 있다", len(exits) == BURST, f"{len(exits)}/{BURST}건"),
        ("V4", "네트워크 연결에 curl 과 목적지가 있다", len(net_ok) == 20, f"{len(net_ok)}/20건 (감지 {len(net)}건)"),
        ("V5", "내장 echo 로 /etc/passwd 에 쓴 것이 보인다", bool(file_ok), f"{len(file_ok)}건"),
        ("V6", "root 명령에서 sshd 까지 부모가 이어진다", any(c.startswith("sshd") for c in chain), " → ".join(chain) or "없음"),
        ("V7", "root 로 바뀐 뒤에도 로그인한 사용자가 남는다", who.get("uid") == 0 and who.get("auid") == 1000,
         f"uid={who.get('uid')}, 로그인 uid={who.get('auid')}"),
    ]
    print(f"marker={mark}")
    for key, what, ok, detail in results:
        print(f"{'✅' if ok else '❌'} {key} {what} ({detail})")
    print("마지막 명령 후 전부 조회되기까지: " + (f"{arrived:.1f}초" if arrived is not None else f"{WAIT_SEC}초 안에 도착하지 않음"))
    print('Grafana: http://localhost:3000/explore → Loki → {service_name="tetragon"} | host_name="target-vm"')
    return 0 if all(ok for _, _, ok, _ in results) else 1


def ssh_check() -> int:
    mark, port, count, rejects = f"m{uuid.uuid4().hex[:8]}", 45871, 100, 30
    start = time.time_ns() - 10**9
    ips = {via: run([*VM_COMPOSE, "exec", "-T", via, "hostname", "-i"]).split()[0] for via in ("vm", "client")}

    # 같은 계정, 같은 키로 두 IP 에서 동시에 접속한다. client 만 root 로 바꾸고, 부모와 분리된 프로세스를 남긴다
    loop = f"for i in $(seq {count}); do /bin/true {mark}-cmd-{{via}}-$i; sleep 0.02; done"
    extra = (f"; sudo su - -c '/bin/true {mark}-root; curl -s -m 2 http://10.0.2.2:{port}/{mark}-net; echo \"# {mark}\" >> /etc/passwd'"
             f"; (setsid sh -c 'sleep 4; /bin/true {mark}-late' >/dev/null 2>&1 </dev/null &)")
    threads = [threading.Thread(target=ssh, args=(loop.format(via="vm"),), kwargs={"via": "vm", "host": "vm"}),
               threading.Thread(target=ssh, args=(loop.format(via="client") + extra,), kwargs={"via": "client", "host": "vm"})]
    [t.start() for t in threads]
    [t.join() for t in threads]

    # 실패한 접속과 위조 시도
    ssh("true", via="client", host="vm", user=f"{mark}-nouser", check=False)
    # 거부된 sshd 는 로그를 남기고 바로 종료해서 수집 조건에 따라 빠질 수 있다. 한 번으로는 운 좋게 통과하므로 여러 번 한다
    run([*VM_COMPOSE, "exec", "-T", "client", "sh", "-c", f"for i in $(seq {rejects}); do {' '.join(SSH)} root@vm true; done"], check=False)
    ssh("true", via="client", host="vm", user=f"{mark}-x from 6.6.6.6 port 1", check=False)
    ssh(f"logger -t sshd 'Accepted publickey for {mark}-fake from 6.6.6.6 port 1 ssh2'")
    # 접속에서 벗어나는 방법 세 가지
    ssh(f"sudo systemd-run --quiet --wait /bin/true {mark}-esc1; systemd-run --user --quiet --wait /bin/true {mark}-esc2; "
        f"sudo sh -c 'echo 1000 > /proc/self/loginuid; /bin/true {mark}-esc3'")
    time.sleep(3)  # 남겨 둔 프로세스가 끝나기를 기다린다
    sent = time.time()

    def args(x: tuple) -> str:
        return x[1].get("app_ebpf_arguments", "")

    def leaf(word: str, **want: str) -> list:  # 감싼 셸이 아니라 /bin/true 자신
        want = want or {"app_ebpf_policy": "exec-session"}
        return [x for x in ebpf if all(x[1].get(k) == v for k, v in want.items())
                and x[1].get("process_executable_path") == "/bin/true" and f"{mark}-{word}" in args(x)]

    basic = {"app_ebpf_event": "process_exec"}  # 정책 없이 나오는 기본 이벤트
    while True:
        ebpf = loki_lines('{service_name="tetragon"} | host_name="target-vm" | app_ebpf_event=~"process_exec|process_kprobe"', start)
        logs = loki_lines('{service_name="os-login"} | host_name="target-vm"', start)
        if (leaf("esc3", **basic) and leaf("late", **basic)) or time.time() - sent > WAIT_SEC:
            break
        time.sleep(1)

    def login_events(event: str) -> list:
        return [x for x in logs if x[1].get("app_login_event") == event]

    accepted = {x[1]["app_ssh_connection_id"]: x[1] for x in login_events("accepted")}
    closed = {x[1]["app_ssh_connection_id"]: x[0] for x in login_events("closed")}
    connection = {x[1]["app_session_id"]: x[1]["app_ssh_connection_id"] for x in login_events("session")}
    failed = [x[1] for x in login_events("failed")]

    def login_of(x: tuple) -> dict:  # 이벤트 → 세션 번호 → sshd 접속 → IP, 계정
        return accepted.get(connection.get(x[1].get("app_session_id")), {})

    def ip_of(x: tuple) -> str:
        return login_of(x).get("client_address", "(없음)")

    by = {via: Counter(ip_of(x) for x in leaf(f"cmd-{via}-")) for via in ips}
    login = {via: login_of((leaf(f"cmd-{via}-") or [(0, {})])[0]) for via in ips}
    after_root = {
        "명령": leaf("root"),
        "네트워크": [x for x in ebpf if x[1].get("destination_port") == str(port) and f"{mark}-net" in args(x)],
        "파일": [x for x in ebpf if x[1].get("file_path") == "/etc/passwd" and mark in args(x)],
    }
    late = leaf("late")
    late_ok = len(late) == 1 and ip_of(late[0]) == ips["client"] and late[0][0] > closed.get(login_of(late[0]).get("app_ssh_connection_id"), 2**63)
    fail_ip = {a["user_name"]: a["client_address"] for a in failed}
    rejected = sum(a["user_name"] == "root" and a["client_address"] == ips["client"] for a in failed)
    forged = [x for x in logs if f"{mark}-fake" in x[2]]
    escape = {how: (leaf(word, **basic), leaf(word)) for how, word in
              {"systemd-run": "esc1", "systemd-run --user": "esc2", "loginuid 덮어쓰기": "esc3"}.items()}

    # Loki 쿼리 하나로 root 전환 명령 → 세션 → 접속 → IP 를 잇는다
    join = ('sum by (app_session_id, app_ebpf_arguments) (count_over_time({service_name="tetragon"} | app_ebpf_policy="exec-session"'
            f' | process_executable_path="/usr/bin/sudo" | app_ebpf_arguments=~".*{mark}-root.*" [5m]))'
            ' * on (app_session_id) group_left (app_ssh_connection_id)'
            ' (max by (app_session_id, app_ssh_connection_id) (count_over_time({service_name="os-login"} | app_login_event="session" [5m])) > bool 0)'
            ' * on (app_ssh_connection_id) group_left (client_address, user_name)'
            ' (max by (app_ssh_connection_id, client_address, user_name) (count_over_time({service_name="os-login"} | app_login_event="accepted" [5m])) > bool 0)')
    with urllib.request.urlopen(f"{LOKI}/loki/api/v1/query?" + urllib.parse.urlencode({"query": join}), timeout=10) as r:
        joined = [x["metric"] for x in json.load(r)["data"]["result"]]

    results = [
        ("S1", "접속 로그의 IP, 계정, 키가 맞다", len(set(ips.values())) == 2 and all(
            login[v].get("client_address") == ips[v] and login[v].get("user_name") == "appuser"
            and login[v].get("app_login_key_fingerprint", "").startswith("SHA256:") for v in ips), f"{ips}"),
        ("S2", "동시에 접속해도 명령이 섞이지 않는다", all(by[v] == Counter({ips[v]: count}) for v in ips), f"{ {v: dict(c) for v, c in by.items()} }"),
        ("S3", "root 전환 뒤의 명령, 네트워크, 파일이 같은 접속에 붙는다", all(
            len(v) == 1 and ip_of(v[0]) == ips["client"] and v[0][1].get("process_user_id") == "0" for v in after_root.values()),
            f"{ {k: [ip_of(x) for x in v] for k, v in after_root.items()} }"),
        ("S4", "로그아웃 뒤에 실행된 명령도 원래 접속에 붙는다", late_ok, f"{[ip_of(x) for x in late]}, 부모와 분리된 프로세스"),
        ("S5", "실패한 접속이 IP 와 함께 남는다", fail_ip.get(f"{mark}-nouser") == ips["client"] and rejected == rejects,
         f"없는 계정 {int(f'{mark}-nouser' in fail_ip)}/1건, 거부된 키 {rejected}/{rejects}건"),
        ("S6", "위조한 로그에 속지 않는다", not forged and fail_ip.get(f"{mark}-x from 6.6.6.6 port 1") == ips["client"],
         f"logger {len(forged)}건, 가짜 IP 로 기록된 것 {sum(a['client_address'] == '6.6.6.6' for a in failed)}건"),
        ("S7", "쿼리 하나로 IP 와 root 전환 명령이 나온다", len(joined) == 1 and joined[0].get("client_address") == ips["client"],
         f"{[(m.get('client_address'), m.get('user_name'), m.get('app_ebpf_arguments', '')[:36]) for m in joined]}"),
        ("S8", "(한계) 접속에서 벗어나는 방법이 있고, 그래도 실행 기록은 남는다", all(
            len(b) == 1 and all(ip_of(x) == "(없음)" for x in e) for b, e in escape.values()),
            ", ".join(f"{how}: 기록 {len(b)}건, 로그인 uid {[x[1].get('app_ebpf_login_uid') for x in b]}, 세션 {[x[1].get('app_session_id') for x in e]}"
                      for how, (b, e) in escape.items())),
    ]
    print(f"marker={mark}")
    for key, what, ok, detail in results:
        print(f"{'✅' if ok else '❌'} {key} {what} ({detail})")
    print("대시보드: http://localhost:3000/d/ssh-session")
    return 0 if all(ok for _, _, ok, _ in results) else 1


ALERT_NET = "otel-lab-ebpf-alert"


def alert_check() -> int:
    rule = "ssh-fail-then-success"
    try:
        urllib.request.urlopen(f"{GRAFANA}/api/v1/provisioning/alert-rules/{rule}", timeout=5).close()
    except OSError as e:
        raise SystemExit(f"{GRAFANA} 에 알림 규칙이 없습니다 ({e}). docker compose -f infra/docker-compose.yml restart grafana 를 먼저 실행하세요.")

    # 규칙은 IP 별로 10분 치를 센다. 전에 쓴 IP 가 다시 걸리지 않도록 실행마다 새 IP 를 고른다.
    # internal 이라 게이트웨이가 없어서 VM 컨테이너의 기본 경로가 바뀌지 않는다
    vm = run([*VM_COMPOSE, "ps", "-q", "vm"])
    if not vm:
        raise SystemExit("VM 이 없습니다. 먼저 vm-up 을 실행하세요.")
    run(["docker", "network", "create", "--internal", "--subnet", "10.213.0.0/16", ALERT_NET], check=False)
    run(["docker", "network", "connect", "--alias", "alert-vm", ALERT_NET, vm], check=False)
    bad, good = (f"{' '.join(SSH)} {who}@alert-vm true" for who in ("root", "appuser"))
    plans = {"attack": [bad] * 3 + [good], "fail": [bad] * 3, "ok": [good], "two": [bad] * 2 + [good], "reversed": [good] + [bad] * 3}
    ips = {k: f"10.213.{random.randint(1, 254)}.{random.randint(2, 254)}" for k in plans}
    start = time.time_ns() - 10**9

    def client(name: str) -> None:
        run(["docker", "run", "--rm", "--network", ALERT_NET, "--ip", ips[name], "-v", "otel-lab-ebpf-vm_keys:/keys:ro",
             "--entrypoint", "sh", "otel-lab/ebpf-vm", "-c", "; ".join(plans[name])], check=False)

    def alerts() -> dict[str, list]:
        got = [x for x in loki_lines('{service_name="alert"} | app_alert_status="firing"', start)]
        return {k: [x for x in got if x[1].get("client_address") == ip] for k, ip in ips.items()}

    try:
        threads = [threading.Thread(target=client, args=(k,)) for k in plans]
        [t.start() for t in threads]
        [t.join() for t in threads]
        sent = time.time()
        while time.time() - sent < WAIT_SEC and not (alerts()["attack"] and alerts()["reversed"]):
            time.sleep(1)
        time.sleep(25)  # 규칙이 두 번 더 평가되는 동안 중복이나 잘못된 알림이 오는지 본다
    finally:
        run(["docker", "network", "disconnect", ALERT_NET, vm], check=False)
        run(["docker", "network", "rm", ALERT_NET], check=False)

    got = alerts()
    logs = loki_lines('{service_name="os-login"} | app_login_event=~"accepted|failed"', start)
    seen = {k: Counter(x[1]["app_login_event"] for x in logs if x[1].get("client_address") == ip) for k, ip in ips.items()}
    accepted = {x[1]["client_address"]: x[0] for x in logs if x[1]["app_login_event"] == "accepted"}
    with urllib.request.urlopen(f"{GRAFANA}/api/prometheus/grafana/api/v1/rules", timeout=10) as r:
        firing = {a["labels"].get("client_address") for g in json.load(r)["data"]["groups"] for x in g["rules"] if x.get("uid") == rule
                  for a in x.get("alerts", []) if a["state"].startswith("Alerting")}

    first = got["attack"][0] if got["attack"] else (0, {}, "")
    delay = f"성공한 지 {(first[0] - accepted.get(ips['attack'], 0)) / 1e9:.1f}초 뒤" if got["attack"] else "오지 않음"

    def quiet(name: str, **want: int) -> bool:  # 접속 로그는 기대한 대로 있는데 알림은 없다
        return dict(seen[name]) == want and not got[name]

    results = [
        ("A1", "3번 실패한 뒤 성공하면 알린다", first[1].get("app_alert_fail_count") == "3" and first[1].get("user_name") == "appuser"
         and first[1].get("host_name") == "target-vm", f"{first[1].get('app_alert_summary')}, {delay}"),
        ("A2", "실패만 하면 알리지 않는다", quiet("fail", failed=3), f"{dict(seen['fail'])}, 알림 {len(got['fail'])}건"),
        ("A3", "성공만 하면 알리지 않는다 (다른 IP 의 실패와 섞이지 않는다)", quiet("ok", accepted=1), f"{dict(seen['ok'])}, 알림 {len(got['ok'])}건"),
        ("A4", "2번 실패한 뒤 성공하면 알리지 않는다", quiet("two", failed=2, accepted=1), f"{dict(seen['two'])}, 알림 {len(got['two'])}건"),
        ("A5", "조건에 계속 걸려 있어도 한 번만 알린다", len(got["attack"]) == 1 and ips["attack"] in firing,
         f"알림 {len(got['attack'])}건, 규칙은 아직 {'켜져 있음' if ips['attack'] in firing else '꺼져 있음'}"),
        ("A6", "(한계) 성공한 뒤 3번 실패해도 알린다", len(got["reversed"]) == 1, f"{dict(seen['reversed'])}, 알림 {len(got['reversed'])}건"),
    ]
    print(f"IP={ips}")
    for key, what, ok, detail in results:
        print(f"{'✅' if ok else '❌'} {key} {what} ({detail})")
    if any(len(v) > 1 for v in got.values()):
        print("같은 알림이 두 번 이상 왔습니다. 이 규칙을 읽은 Grafana 가 두 개 이상 떠 있는지 확인하세요.")
    return 0 if all(ok for _, _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    actions = {"up": up, "check": check, "down": down, "vm-up": vm_up, "vm-check": vm_check, "ssh-check": ssh_check,
               "alert-check": alert_check, "vm-down": vm_down}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        raise SystemExit(__doc__)
    sys.exit(actions[sys.argv[1]]())
