"""실험 020: 윗단이 차단 요청을 받아 실제로 막고, 풀고, 되돌리는지 확인하는 스크립트.

사전 조건: python -I scripts/request_shell.py up (실험 016)

사용법
  python -I scripts/block_lab.py up       # 차단 서버를 띄우고 VM 에 차단 프로그램을 깐다
  python -I scripts/block_lab.py rules    # 가짜 알림, 내부 IP, 한꺼번에 많은 IP 등을 막지 않는지 (몇 초)
  python -I scripts/block_lab.py check    # 실제로 SSH 대입 공격을 하고 막히는지, 사람이 풀면 풀리는지 (약 1분)
  python -I scripts/block_lab.py web      # VM 안에 Docker 와 k8s 로 nginx 를 띄운다. 실험 017 을 한 VM 이라야 한다. 끝나면 web-down
  python -I scripts/block_lab.py open     # 이미 열린 접속과 컨테이너도 막히는지 흔한 방화벽 규칙과 비교 (약 1분)
  python -I scripts/block_lab.py reverse  # 뚫린 서버나 컨테이너가 공격자에게 거꾸로 접속하는 것과 IPv6 도 막히는지 (약 30초)
  python -I scripts/block_lab.py expire   # 시간이 지나면 풀리는지, 차단 서버가 죽거나 방화벽이 초기화되면 어떻게 되는지 (약 1분)
  python -I scripts/block_lab.py reboot   # 감시 대상 서버를 다시 켜도 막는지 (약 1분)
  python -I scripts/block_lab.py down

직접 쓰기
  python -I scripts/block_lab.py list
  python -I scripts/block_lab.py block <IP> [초]
  python -I scripts/block_lab.py unblock <IP>

막으면 안 되는 IP 는 infra/elastic/never-block/ 에 적는다 (example.txt 참고).
"""
from __future__ import annotations

import contextlib
import json
import random
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8")
import elastic_forward as fwd  # noqa: E402
import elastic_lab as lab  # noqa: E402
from ebpf_lab import ALERT_NET, ROOT, SSH, VM_COMPOSE, run, ssh  # noqa: E402

COMPOSE = [*lab.COMPOSE, "--profile", "forward", "--profile", "block"]
API = "http://127.0.0.1:8097"  # localhost 로 적으면 Windows 가 IPv6 부터 시도해서 부를 때마다 2초가 걸린다
NET = f"{ALERT_NET}-ext"  # 공인 IP 대역을 쓰지만 --internal 이라서 밖으로 나가지 않는다
NEVER = ROOT / "infra/elastic/never-block"
PORTS = {22: "SSH", 80: "웹 (VM)", 81: "웹 (Docker)", 84: "웹 (k8s hostPort)", 82: "웹 (k8s NodePort)"}
VIA = {82: 30082}  # VM 안에서는 포트 번호가 다르다 (infra/ebpf/vm/run.sh)
NGINX, KUBECTL = "nginx:1.27-alpine", "sudo /opt/k3s/bin/kubectl"
K8S = f"""apiVersion: v1
kind: Namespace
metadata: {{name: block}}
---
apiVersion: apps/v1
kind: DaemonSet
metadata: {{name: nginx, namespace: block}}
spec:
  selector: {{matchLabels: {{app: nginx}}}}
  template:
    metadata: {{labels: {{app: nginx}}}}
    spec:
      containers:
        - {{name: nginx, image: "{NGINX}", imagePullPolicy: Never, ports: [{{containerPort: 80, hostPort: 84}}]}}
---
apiVersion: v1
kind: Service
metadata: {{name: nginx, namespace: block}}
spec: {{type: NodePort, selector: {{app: nginx}}, ports: [{{port: 80, nodePort: 30082}}]}}
"""
UNIT = """[Unit]
Description=lab: apply the block list to nftables
After=network.target
StartLimitIntervalSec=0
[Service]
EnvironmentFile=/etc/lab-block.env
Environment=PATH=/usr/sbin:/usr/bin:/sbin:/bin:/opt/k3s/bin
ExecStart=/usr/bin/python3 -u /opt/lab-block/enforce.py
Restart=always
RestartSec=1
[Install]
WantedBy=multi-user.target
"""
# 방화벽 서비스들이 하는 것처럼 네트워크가 열리기 전에 돈다. 그렇게 하지 않으면 SSH 가 먼저 열린다
RESTORE = """[Unit]
Description=lab: restore the block list before the network is up
DefaultDependencies=no
Wants=network-pre.target
Before=network-pre.target shutdown.target
After=local-fs.target nftables.service ufw.service
Conflicts=shutdown.target
[Service]
Type=oneshot
RemainAfterExit=yes
EnvironmentFile=/etc/lab-block.env
ExecStart=/usr/bin/python3 /opt/lab-block/enforce.py --restore
[Install]
WantedBy=multi-user.target
"""


# ── 준비 ──
def up() -> None:
    env = lab.settings()
    if missing := [k for k in ("BLOCK_SEND_TOKEN", "BLOCK_READ_TOKEN", "BLOCK_ADMIN_TOKEN") if k not in env]:
        env |= {k: secrets.token_hex(16) for k in missing}
        lab.ENV_FILE.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    run([*COMPOSE, "up", "-d", "--force-recreate", "blocker", "forwarder-block", "forwarder"])
    lab.wait("차단 서버", 30, lambda: api("GET", "/status")[0] == 200)
    fwd.sync_clock()
    agent = (ROOT / "infra/elastic/block-agent/enforce.py").read_text(encoding="utf-8")
    fwd.root(f"""mkdir -p /opt/lab-block
cat > /opt/lab-block/enforce.py <<'PY'
{agent}
PY
install -m 600 /dev/null /etc/lab-block.env
printf 'BLOCK_URL=http://blocker.lab:8097/blocks\\nREAD_TOKEN={env["BLOCK_READ_TOKEN"]}\\n' > /etc/lab-block.env
cat > /etc/systemd/system/lab-block.service <<'UNIT'
{UNIT}UNIT
cat > /etc/systemd/system/lab-block-restore.service <<'UNIT'
{RESTORE}UNIT
resolvectl flush-caches  # 컨테이너를 다시 만들면 IP 가 바뀌는데 VM 은 예전 IP 를 기억한다
systemctl daemon-reload; systemctl enable -q lab-block lab-block-restore; systemctl restart lab-block""")
    lab.wait("서버의 차단 프로그램", 30, lambda: time.time() - max((x["at"] for x in api("GET", "/status")[1]["servers"].values()), default=0) < 3)


def down() -> None:
    fwd.root("""systemctl disable -q --now lab-block lab-block-restore; rm -rf /opt/lab-block /var/lib/lab-block /etc/lab-block.env /etc/systemd/system/lab-block.service /etc/systemd/system/lab-block-restore.service; systemctl daemon-reload
nft delete table inet lab_block 2>/dev/null; nft delete table inet lab_naive 2>/dev/null; true""")
    run([*COMPOSE, "rm", "-sf", "blocker", "forwarder-block"])
    run(["docker", "volume", "rm", "otel-lab-elastic_blocks"], check=False)
    print("차단 서버와 VM 의 차단 프로그램, 방화벽 규칙을 지움")


def api(method: str, path: str, body: object = None, token: str | None = "BLOCK_ADMIN_TOKEN") -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"} | ({"Authorization": f"Bearer {lab.settings().get(token, token)}"} if token else {})
    request = urllib.request.Request(API + path, json.dumps(body).encode() if body is not None else None, headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def web() -> None:
    """컨테이너와 k8s 로 가는 요청도 막히는지 보려고 VM 안에 nginx 를 띄운다. 이미지와 k3s 는 실험 017 이 넣어 둔 것을 쓴다."""
    fwd.root(f"""systemctl start docker lab-k3s
docker rm -f block-nginx 2>/dev/null; docker run -d --name block-nginx -p 81:80 {NGINX}
cat > /opt/k3s/block.yaml <<'YAML'
{K8S}YAML""")
    lab.wait("k3s", 120, lambda: " Ready" in ssh(f"{KUBECTL} get nodes", check=False))
    lab.wait("k8s 배포", 90, lambda: "nginx" in ssh(f"{KUBECTL} apply -f /opt/k3s/block.yaml", check=False))  # 막 뜬 k3s 는 첫 요청에 늦게 답한다
    lab.wait("컨테이너와 k8s 의 웹", 90, lambda: len(active_ports()) == len(PORTS))


def web_down() -> None:
    fwd.root("""docker rm -f block-nginx 2>/dev/null; systemctl stop docker docker.socket
if systemctl is-active -q lab-k3s; then /opt/k3s/bin/kubectl delete -f /opt/k3s/block.yaml --ignore-not-found --timeout=60s; systemctl stop lab-k3s; fi; rm -f /opt/k3s/block.yaml""")
    print("VM 안의 Docker 와 k3s 를 멈춤")


# ── 밖에서 접속해 보기 ──
# 1초에 두 번씩 새로 접속해 보고(new), 처음에 연 접속으로도 계속 요청한다(open). 한 줄에 "시각 종류 포트 결과"
PROBE = r"""
ssh_cmd="$1"; sec=$2; attack="$3"; shift 3
say() { echo "$EPOCHREALTIME $1 $2 $3"; }
fresh() {
  local ask=''; [ $1 = 22 ] || ask=$'HEAD / HTTP/1.0\r\n\r\n'
  l=$(timeout 2 bash -c 'exec 3<>/dev/tcp/alert-vm/$0; printf "$1" >&3; read -r -t 2 l <&3; echo "$l"' $1 "$ask" 2>/dev/null)
  [[ $l == SSH* || $l == HTTP* ]] && say new $1 ok || say new $1 no
}
kept() {
  if [ $1 = 22 ]; then $ssh_cmd appuser@alert-vm 'while echo tick; do sleep 0.5; done' 2>/dev/null | while read -r _; do say open 22 ok; done; say open 22 end
  else
    exec 3<>/dev/tcp/alert-vm/$1
    while :; do
      printf 'HEAD / HTTP/1.1\r\nHost: lab\r\n\r\n' >&3 || break
      n=0; while read -r -t 3 -u 3 l; do n=1; [[ $l == $'\r' ]] && break; done
      [ $n = 1 ] && say open $1 ok || say open $1 no
      sleep 0.5
    done 2>/dev/null; say open $1 end
  fi
}
for p in "$@"; do kept $p & (while :; do fresh $p; sleep 0.5; done) & done
[ -n "$attack" ] && { sleep 5; eval "$attack"; } >/dev/null 2>&1 &
sleep $sec; kill 0
"""
Seen = list[tuple[float, str, int, str]]


@contextlib.contextmanager
def outside() -> Iterator[None]:
    vm = run([*VM_COMPOSE, "ps", "-q", "vm"])
    run(["docker", "network", "create", "--internal", "--subnet", "11.213.0.0/16", NET], check=False)
    run(["docker", "network", "connect", "--alias", "alert-vm", NET, vm], check=False)
    try:
        yield
    finally:
        run(["docker", "network", "disconnect", NET, vm], check=False)
        run(["docker", "network", "rm", NET], check=False)


def address() -> str:
    return f"11.213.{random.randint(1, 254)}.{random.randint(2, 254)}"


def client(ip: str, script: str, *args: object) -> str:
    return subprocess.run(["docker", "run", "--rm", "--init", "--network", NET, "--ip", ip, "-v", "otel-lab-ebpf-vm_keys:/keys:ro",
                           "-e", "SSH_ASKPASS=/bin/echo", "-e", "SSH_ASKPASS_REQUIRE=force", "--entrypoint", "bash", "otel-lab/ebpf-vm", "-c", script, "lab", *map(str, args)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


def probe(ip: str, sec: float, ports: list[int], into: Seen, attack: str = "") -> None:
    out = client(ip, PROBE, " ".join(SSH).replace("ConnectTimeout=3", "ConnectTimeout=20") + " -o BatchMode=yes", sec, attack, *ports)
    into += sorted((float(t), kind, int(port), result) for t, kind, port, result in (x.split() for x in out.splitlines() if x.count(" ") == 3))


def ok(seen: Seen, kind: str, port: int, since: float, until: float = float("inf")) -> list[float]:
    return [t for t, k, p, r in seen if (k, p, r) == (kind, port, "ok") and since <= t <= until]


def active_ports() -> list[int]:
    return [p for p in PORTS if p in (22, 80) or ssh(f"curl -s -m 2 -o /dev/null 10.0.2.15:{VIA.get(p, p)}/ && echo ok", check=False) == "ok"]


# ── 시험 ──
def twentieth(ip: str) -> float:
    """룰이 세는 기록(rules.toml 의 lab-ssh-many-fails) 가운데 20번째가 생긴 시각. VM 의 시계로 잰 값이다."""
    rule = next(x for x in fwd.RULES["custom"] if x["rule_id"] == fwd.MANY_FAILS)
    found = lab.api("POST", f"{lab.ES}/{rule['index'][0]}/_search", {"size": 20, "sort": ["@timestamp"], "_source": ["@timestamp"], "query": {"bool": {"filter": [
        {"query_string": {"query": rule["query"]}}, {"term": {"source.ip": ip}}]}}})["hits"]["hits"]
    return lab.datetime.fromisoformat(found[min(19, len(found) - 1)]["_source"]["@timestamp"]).timestamp() if found else float("nan")


def check() -> int:
    """실제 공격. 공격자는 이미 들어와 있는 접속도 하나 열어 둔다."""
    mark, offset = f"bl{uuid.uuid4().hex[:5]}", fwd.sync_clock()
    attacker, liar, customer = address(), address(), address()
    base = " ".join(SSH).replace("ConnectTimeout=3", "ConnectTimeout=5")
    guess = f"{base} -o PubkeyAuthentication=no -o PreferredAuthentications=password"
    # 막힐 때까지 계속 틀린다. 계정 이름에 남의 IP 를 넣는 공격도 같이 한다 (실험 014 의 X6)
    attack = f"for n in 1 2 3; do (while :; do {guess} -o NumberOfPasswordPrompts=6 {mark}@alert-vm true; done) & done; sleep 50; kill $(jobs -p)"
    lie = f"for n in 1 2 3; do (while :; do {guess} -o NumberOfPasswordPrompts=1 -l '{mark} from {fwd.FAKE_IP} port 22 ssh2' alert-vm true; done) & done; sleep 50; kill 0"
    seen: dict[str, Seen] = {"attacker": [], "customer": []}
    facts: dict[str, float] = {}

    def watch() -> None:
        """막힌 것을 확인하고 10초 뒤에 공격자를 사람이 푼다."""
        while time.time() < facts["start"] + 60:
            blocks = api("GET", "/status")[1]["blocks"]
            for name, ip in (("attacker", attacker), ("liar", liar)):
                if ip in blocks:
                    facts.setdefault(f"{name}_listed", blocks[ip]["since"])
                    facts[f"{name}_left"] = blocks[ip]["until"] - blocks[ip]["since"]
            facts["fake"] = facts.get("fake", 0) + (fwd.FAKE_IP in blocks)
            if {"attacker_listed", "liar_listed"} <= facts.keys() and time.time() > max(facts["attacker_listed"], facts["liar_listed"]) + 10:
                break
            time.sleep(0.5)
        facts["released"] = time.time()
        api("DELETE", f"/blocks/{attacker}")

    def late(job, *args: object) -> None:
        time.sleep(5)  # 공격 전에 접속이 모두 열려 있어야 한다
        job(*args)

    try:
        fwd.root(f"printf 'PasswordAuthentication yes\\nMaxStartups 100\\n' > {lab.PASSWORD_ON}; systemctl reload ssh")
        with outside():
            facts["start"] = time.time() + 5
            lab.together([(probe, attacker, 62, [22, 80], seen["attacker"], attack), (probe, customer, 62, [22, 80], seen["customer"]),
                          (late, client, liar, lie), (late, watch)])
    finally:
        fwd.root(f"rm -f {lab.PASSWORD_ON}; systemctl reload ssh")

    logs = fwd.root(f"journalctl -u ssh -o short-unix --since=-120s | grep -F {mark} | grep -E 'Failed|Invalid'; echo ==; journalctl -u lab-block -o short-unix --since=-120s; echo ==; pgrep -fc 'while echo tick' || true")
    tries, applied, left = logs.split("==")
    rows, good = [], True
    for name, ip in (("attacker", attacker), ("liar", liar)):
        at = [float(x.split()[0]) - offset for x in tries.splitlines() if f"from {ip} " in x]
        put = [float(x.split()[0]) - offset for x in applied.splitlines() if f"'{ip}'" in x.partition("새로")[2].partition("뺀")[0]]
        fine = bool(at and put and f"{name}_listed" in facts) and at[-1] < put[0] + 2  # sshd 는 이미 받은 비밀번호를 2초쯤 뒤에 틀렸다고 적는다
        good &= fine
        rows.append((name, ip, at, put, fine))
        if at and put:
            limit = twentieth(ip) - offset
            print(f"{'대입 공격' if name == 'attacker' else '계정 이름에 남의 IP 를 넣은 공격'} {ip}: 20번째 실패까지 {limit - at[0]:.1f}초 → 차단 요청까지 {facts[f'{name}_listed'] - limit:.1f}초 → 방화벽까지 {put[0] - facts[f'{name}_listed']:.1f}초."
                  f" 합쳐서 {put[0] - at[0]:.1f}초. 그동안 {len(at)}번 시도, 막고 2초 뒤부터 {sum(t > put[0] + 2 for t in at)}번 {'✅' if fine else '❌'}")
        else:
            print(name, ip, "❌", len(at), put, facts)
    cut = rows[0][3][0] if rows[0][3] else facts["start"]
    a, c = seen["attacker"], seen["customer"]
    for kind, port in (("open", 22), ("open", 80), ("new", 22), ("new", 80)):
        before, during, after = ok(a, kind, port, 0, cut), ok(a, kind, port, cut + 1, facts["released"]), ok(a, kind, port, facts["released"])
        back = f"풀고 {after[0] - facts['released']:.1f}초 뒤 다시 됨" if after else "풀어도 돌아오지 않음"
        fine = bool(before) and not during and bool(after) == (kind == "new")
        good &= fine
        print(f"공격자의 {'열려 있던' if kind == 'open' else '새'} 접속, {PORTS[port]}: 막기 전 {len(before)}번 됨, 막힌 동안 {len(during)}번, {back} {'✅' if fine else '❌'}")
    for kind, port in (("open", 22), ("new", 22), ("new", 80)):
        bad = [t for t, k, p, r in c if (k, p) == (kind, port) and r != "ok"]
        good &= not bad and len(ok(c, kind, port, 0)) > 20
        print(f"고객의 {'열려 있던' if kind == 'open' else '새'} 접속, {PORTS[port]}: {len(ok(c, kind, port, 0))}번 됨, {len(bad)}번 실패 {'✅' if not bad else '❌ 막은 시각부터 ' + ', '.join(f'{t - cut:+.1f}초' for t in bad)}")
    print(f"막는 시간 {facts.get('attacker_left', 0):.0f}초, 계정 이름에 넣은 {fwd.FAKE_IP} 이 막힌 횟수 {facts['fake']:.0f}, 서버에 남은 공격자의 프로세스 {left.strip()}개")
    good &= not facts["fake"] and left.strip() == "0"
    # 사람이 푼 뒤에 같은 알림이 다시 온다
    again = next(x for x in fwd.received(facts["start"]) if x.get("block_ip") == attacker)
    answer = api("POST", "/alerts", again, "BLOCK_SEND_TOKEN")[1].get("result")
    good &= answer == "사람이 푼 IP"
    print("풀고 나서 같은 알림을 다시 받으면:", answer)
    api("DELETE", f"/blocks/{liar}")
    return int(not good)


NAIVE = """table inet lab_naive {{
  chain input {{ type filter hook input priority 0; ct state established,related accept; ip saddr {ip} drop; }}
}}"""
NO_CLOSE = """table inet lab_naive {{
  chain from_ip {{ type filter hook prerouting priority -310; ip saddr {ip} drop; }}
  chain to_ip {{ type filter hook postrouting priority 0; ip daddr {ip} drop; }}
}}"""


def open_() -> int:
    """막는 방법 셋을 비교한다. 접속을 열고 12초 뒤에 막고, 다시 12초 뒤에 푼다."""
    ports, offset = active_ports(), fwd.sync_clock()
    ways = {"흔한 규칙 (INPUT, 열린 접속은 통과)": NAIVE, "앞에서 막기만 함 (PREROUTING)": NO_CLOSE, "이 실험 (앞에서 막고 열린 접속도 닫음)": None}
    result: dict[str, tuple[Seen, float, float]] = {}

    def one(name: str, rule: str | None) -> None:
        ip, seen, when = address(), [], []

        def switch() -> None:
            time.sleep(12)  # 세 곳이 동시에 접속을 열어서 PC 가 바쁘면 오래 걸린다
            when.append(time.time())
            if rule:
                fwd.root(f"nft -f - <<'N'\n{rule.format(ip=ip).replace('lab_naive', table)}\nN")
            else:
                assert api("PUT", f"/blocks/{ip}?sec=300")[0] == 200
            time.sleep(12)
            when.append(time.time())
            fwd.root(f"nft delete table inet {table}") if rule else api("DELETE", f"/blocks/{ip}")

        table = f"lab_naive{len(result) + random.randint(10, 9999)}"
        lab.together([(probe, ip, 42, ports, seen), (switch,)])
        result[name] = (seen, *when)

    with outside():
        lab.together([(one, *x) for x in ways.items()])
    print("막은 지 3초 뒤부터 풀 때까지 된 횟수 / 열린 접속이 푼 뒤에 되살아났는가\n")
    print("| 막는 방법 |", " | ".join(f"{PORTS[p]}: 새 접속 | {PORTS[p]}: 열린 접속" for p in ports), "|")
    print("|---|" + "---|---|" * len(ports))
    good = True
    for name in ways:
        seen, on, off = result[name]
        cells = []
        for p in ports:
            new, kept = (len(ok(seen, k, p, on + 3, off)) for k in ("new", "open"))
            assert ok(seen, "new", p, 0, on) and ok(seen, "open", p, 0, on), (name, p, "막기 전에 접속되지 않음")
            back = bool(ok(seen, "open", p, off + 1))
            cells += [f"{new}번" if new else "막힘", f"{kept}번 계속됨" if kept else "막힘, 풀면 되살아남" if back else "끊김"]
            good &= ways[name] is not None or (not new and not kept and not back and bool(ok(seen, "new", p, off)))
        print(f"| {name} |", " | ".join(cells), "|")
    return int(not good)


V6 = "2600:1f18:aa"  # VM 안의 가짜 네트워크에서만 쓴다
V6_UP = f"""ip netns add lab6; ip link add lab6a type veth peer name lab6b netns lab6
ip addr add {V6}:f::1/64 dev lab6a nodad; ip link set lab6a up; ip -n lab6 addr add {V6}:f::2/64 dev lab6b nodad; ip -n lab6 link set lab6b up
for a in 1::5 1::6 2::5; do ip -n lab6 addr add {V6}:$a/128 dev lab6b nodad; done; ip route add {V6}::/48 via {V6}:f::2"""


def reverse() -> int:
    """뚫린 서버나 컨테이너가 공격자에게 거꾸로 접속하는 것과 IPv6."""
    ip, good = address(), True
    box = f"lab-listen-{uuid.uuid4().hex[:6]}"
    froms = {"VM": f"curl -s -m 2 -o /dev/null http://{ip}/"}
    if 81 in active_ports():
        froms |= {"Docker 컨테이너": f"sudo docker exec block-nginx wget -q -T 2 -O /dev/null http://{ip}/",
                  "k8s 파드": f"{KUBECTL} -n block exec daemonset/nginx -- wget -q -T 2 -O /dev/null http://{ip}/"}
    froms |= {f"IPv6 {a} → VM": f"echo | sudo ip netns exec lab6 nc -6 -w 2 -s {V6}:{a} {V6}:f::1 22 | grep -q SSH" for a in ("1::5", "1::6", "2::5")}

    def look() -> dict[str, bool]:
        return {k: ssh(f"({v}) >/dev/null 2>&1 && echo ok", check=False) == "ok" for k, v in froms.items()}

    try:
        with outside():
            run(["docker", "run", "-d", "--rm", "--name", box, "--network", NET, "--ip", ip, NGINX])  # 공격자가 기다리는 쪽
            fwd.root(V6_UP)
            time.sleep(2)
            before = look()
            api("PUT", f"/blocks/{ip}?sec=300"), api("PUT", f"/blocks/{V6}:1::5?sec=300")
            until(10, lambda: firewall(ip))
            during = look()
            api("DELETE", f"/blocks/{ip}"), api("DELETE", f"/blocks/{V6}:1::6")  # 같은 /64 면 어느 주소로 풀어도 풀린다
            until(10, lambda: not firewall(ip))
            after = look()
            run(["docker", "rm", "-f", box], check=False)
    finally:
        fwd.root(f"ip netns del lab6; ip link del lab6a 2>/dev/null; ip route del {V6}::/48 2>/dev/null; true")
    print(f"| 접속 (막은 것: 공격자 IP 와 {V6}:1::5) | 막기 전 | 막은 뒤 | 푼 뒤 | |\n|---|---|---|---|---|")
    for k in froms:
        want = (True, k.startswith("IPv6 2::"), True)
        fine = (before[k], during[k], after[k]) == want
        good &= fine
        print(f"| {k} |", " | ".join("됨" if x else "안 됨" for x in (before[k], during[k], after[k])), f"| {'✅' if fine else '❌'} |")
    return int(not good)


def firewall(ip: str) -> bool:
    return ip in ssh("sudo nft list set inet lab_block v4 2>/dev/null", check=False)


def until(seconds: float, ready) -> float | None:
    begin = time.time()
    while time.time() - begin < seconds:
        if ready():
            return time.time() - begin
        time.sleep(0.3)
    return None


# 밖에서 SSH 로 물어보며 재면 그 왕복 시간(PC 가 바쁘면 몇 초)이 섞인다. VM 안에서 0.2초마다 보고, 바뀐 시각만 적는다
WATCH = """prev=; end=$((SECONDS+42))
while [ $SECONDS -lt $end ]; do
  nft list set inet lab_block v4 2>/dev/null | grep -qwF {ip} && now=on || now=off
  [ $now != "$prev" ] && echo "$(date +%s.%N) $now"; prev=$now; sleep 0.2
done"""


def expire() -> int:
    a, b, c, d = (address() for _ in range(4))
    pool = ThreadPoolExecutor(1)
    note, good = NEVER / f"lab-{uuid.uuid4().hex[:6]}.txt", True

    def say(what: str, got: float | None, limit: float, at_least: float = 0) -> None:
        nonlocal good
        fine = got is not None and at_least <= got <= limit
        good &= fine
        print(f"{what}: {'안 됨' if got is None else f'{got:.1f}초'} {'✅' if fine else '❌'}", flush=True)

    try:
        offset, asked = fwd.sync_clock(), {}
        watching = pool.submit(fwd.root, WATCH.format(ip=a))
        time.sleep(3)
        for ip, sec in ((a, 30), (b, 600), (c, 600)):
            asked[ip] = time.time()
            api("PUT", f"/blocks/{ip}?sec={sec}")
        until(20, lambda: firewall(c))
        t = asked[a]
        # SSH 로 물어보며 재면 그 왕복 시간이 섞인다. 서버가 적은 시각으로 잰다
        logs = [x for x in ssh("sudo journalctl -u lab-block -o short-unix --since=-60s").splitlines() if "새로" in x]
        took = [float(next(x for x in logs if f"'{ip}'" in x.partition("새로")[2]).split()[0]) - offset - at for ip, at in asked.items()]
        say("막으라고 한 뒤 방화벽에 들어가기까지 (3번 중 가장 늦은 것)", max(took), 3, -0.5)
        run([*COMPOSE, "kill", "blocker"])
        time.sleep(3)
        say("차단 서버가 죽어 있어도 계속 막음", 0.0 if firewall(a) and firewall(b) else None, 1)
        ssh("sudo nft delete table inet lab_block")
        seen = [(float(x.split()[0]) - offset, x.split()[1]) for x in watching.result().splitlines()]
        print("30초짜리의 변화:", ", ".join(f"{at - t:+.1f}초 {'막힘' if what == 'on' else '안 막힘'}" for at, what in seen))
        fine = [what for _, what in seen] == ["off", "on", "off", "on", "off"]  # 막음, 방화벽 초기화, 다시 막음, 풀림
        say("죽어 있는 동안 방화벽이 초기화되면 다시 막기까지", seen[3][0] - seen[2][0] if fine else None, 13)
        say("차단 서버가 죽어 있어도 30초짜리가 풀리기까지", seen[4][0] - t if fine else None, 33, 29)
        say("그때 10분짜리는 그대로 막음", 0.0 if firewall(b) else None, 1)
        run([*COMPOSE, "up", "-d", "blocker"])
        lab.wait("차단 서버", 20, lambda: api("GET", "/status")[0] == 200)
        left = api("GET", "/status")[1]["listing"].get(b, 0)
        good &= abs(600 - (time.time() - t) - left) < 3
        print(f"차단 서버를 다시 띄운 뒤 남은 시간: {left}초 (막은 지 {time.time() - t:.0f}초)")
        note.write_text(f"{b}  # 시험\n", encoding="utf-8")
        say("막으면 안 되는 목록에 적은 뒤 풀리기까지", until(10, lambda: not firewall(b)), 5)
        print("그 IP 를 다시 막으라고 하면:", code := api("PUT", f"/blocks/{b}")[0])
        good &= code == 409
        note.write_text("203.0.113.300  # 오타\n", encoding="utf-8")
        time.sleep(2)
        code = api("PUT", f"/blocks/{d}")[0]
        kept, again = firewall(c), firewall(b)
        good &= code == 409 and kept and not again
        print(f"목록에 오타가 있으면: 새로 막기 {code}, 이미 막은 것 {'그대로' if kept else '풀림 ❌'}, 목록에 적어서 풀었던 것 {'다시 막힘 ❌' if again else '그대로 풀려 있음'}")
    finally:
        note.unlink(missing_ok=True)
        for x in (a, b, c, d):
            api("DELETE", f"/blocks/{x}")
    return int(not good)


def reboot() -> int:
    bad, customer = address(), address()
    seen: dict[str, Seen] = {bad: [], customer: []}
    when: list[float] = []

    def restart() -> None:
        time.sleep(6)
        when.append(time.time())
        ssh("sudo systemctl reboot", check=False)

    def watch(ip: str) -> None:
        probe(ip, 60, [22], seen[ip])

    with outside():
        api("PUT", f"/blocks/{bad}?sec=600")
        until(10, lambda: firewall(bad))
        lab.together([(watch, bad), (watch, customer), (restart,)])
    good = True
    for p in (22,):
        back = ok(seen[customer], "new", p, when[0] + 10)
        leak = ok(seen[bad], "new", p, when[0])
        good &= bool(back) and not leak
        print(f"{PORTS[p]}: 고객은 {back[0] - when[0]:.0f}초 뒤부터 됨. 막은 IP 가 들어온 것 {len(leak)}번" + (f" ({leak[0] - when[0]:.0f}~{leak[-1] - when[0]:.0f}초)" if leak else "") if back else f"{PORTS[p]}: 다시 켜지지 않음")
    fwd.sync_clock()
    api("DELETE", f"/blocks/{bad}")
    return int(not good)


# 차단 서버와 같은 컨테이너에서 판단만 따로 부른다. 실제 차단 목록은 건드리지 않는다
RULES = """
import os, sys, time
os.environ.update(STORE="/tmp/rules.json")
from datetime import datetime, timezone
import blocker
iso = lambda ago=0: datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat()
def alert(ip, ago=0, **x): return blocker.receive({"action": "block", "block_ip": ip, "time": iso(ago), "rule": "시험", **x})
bad = 0
def expect(what, got, want):
    global bad
    bad += got != want
    print(f"| {what} | {got} | {'✅' if got == want else '❌ ' + str(want)} |")
expect("외부 IP", alert("11.214.0.1"), "막음")
expect("같은 알림이 또 옴", alert("11.214.0.1", 1), "이미 막음")
expect("같은 IP 의 새 알림", (time.sleep(0.1), alert("11.214.0.1"))[1], "연장")
expect("action 이 review", blocker.receive({"action": "review", "block_ip": "11.214.0.2", "time": iso()}), "막을 것 없음")
for ip in ("10.1.2.3", "172.31.0.9", "192.168.0.1", "127.0.0.1", "169.254.169.254", "::ffff:10.1.2.3", "fd00::1"): expect(f"내부 IP {ip}", alert(ip), "막으면 안 되는 IP")
expect("59분 전에 생긴 알림", (alert("11.214.0.3", 3540), round(blocker.state["blocks"]["11.214.0.3"]["until"] - time.time()) in (59, 60))[1], True)
expect("2시간 전에 생긴 알림", alert("11.214.0.4", 7200), "오래된 알림")
expect("시각이 미래인 알림도 1시간까지만", (alert("11.214.0.5", -86400), blocker.state["blocks"]["11.214.0.5"]["until"] - time.time() <= 3600)[1], True)
for text in ("0.0.0.0/0", "11.214.0.0/16", "11.214.0.6; flush ruleset", "", None):
    try: got = alert(text)
    except ValueError: got = "거절"
    expect(f"IP 가 아닌 것 {text!r}", got, "거절" if text else "막을 것 없음")
expect("IPv6 는 /64 로", (alert("2600:1f18:1:2:3::9"), "2600:1f18:1:2::/64" in blocker.state["blocks"])[1], True)
got = [alert(f"11.215.0.{i}") for i in range(1, 61)]
expect("한꺼번에 60개", f"막음 {got.count('막음')}, 보류 {sum(x.startswith('보류') for x in got)}", f"막음 {blocker.MAX_NEW - 4}, 보류 {60 - blocker.MAX_NEW + 4}")
raise SystemExit(bool(bad))
"""


def rules() -> int:
    print(run([*COMPOSE, "exec", "-T", "-w", "/app", "forwarder-block", "python", "-B", "-c", fwd.DECIDE]), "\n")
    print("| 받은 것 | 한 일 | |\n|---|---|---|")
    p = subprocess.run([*COMPOSE, "exec", "-T", "-w", "/app", "blocker", "python", "-B", "-"], input=RULES.encode(), capture_output=True)
    print(p.stdout.decode("utf-8") + p.stderr.decode("utf-8", "replace")[-500:], end="")
    good, ip = p.returncode == 0, address()
    alert = {"action": "block", "block_ip": ip, "time": lab.datetime.now(lab.timezone.utc).isoformat()}
    for what, call, want in (
            ("토큰 없이 알림을 보냄", ("POST", "/alerts", alert, None), 401), ("틀린 토큰", ("POST", "/alerts", alert, "x" * 32), 401), ("빈 토큰", ("POST", "/alerts", alert, ""), 401),
            ("서버의 토큰으로 막기", ("POST", "/alerts", alert, "BLOCK_READ_TOKEN"), 403), ("서버의 토큰으로 풀기", ("DELETE", f"/blocks/{ip}", None, "BLOCK_READ_TOKEN"), 403),
            ("전달 프로그램의 토큰으로 풀기", ("DELETE", f"/blocks/{ip}", None, "BLOCK_SEND_TOKEN"), 403), ("생존 신호", ("POST", "/alerts", {"type": "heartbeat"}, "BLOCK_SEND_TOKEN"), 200)):
        code = api(*call)[0]
        good &= code == want
        print(f"| {what} | {code} | {'✅' if code == want else '❌'} |")
    good &= ip not in api("GET", "/status")[1]["blocks"]
    return int(not good)


# ── 사람이 직접 쓰는 것 ──
def show() -> None:
    s = api("GET", "/status")[1]
    if any(int(v["applied"]) != len(s["listing"]) for v in s["servers"].values()):
        time.sleep(3)  # 방금 바뀐 것은 서버가 아직 적용하는 중일 수 있다
        s = api("GET", "/status")[1]
    if s["list_error"]:
        print("⚠ 막으면 안 되는 목록을 읽지 못해서 새로 막지 않고 있음:", s["list_error"])
    for ip, v in s["blocks"].items():
        left = s["listing"].get(ip, 0)
        print(f"{ip:<20} {left // 60}분 {left % 60}초 남음  {'사람이 막음' if v['by'] == 'human' else v['why']}  {v['host'] or ''}")
    print(f"막음 {len(s['listing'])}개, 너무 많아서 보류 {len(s['held'])}개 {list(s['held'])[:10]}, 사람이 풀어서 자동으로 막지 않는 IP {len(s['released'])}개")
    for name, v in s["servers"].items():
        late = time.time() - v["at"]
        print(f"{'⚠ ' if late > 30 or int(v['applied']) != len(s['listing']) else ''}서버 {name}: {late:.0f}초 전에 목록을 가져감, 방화벽에 {v['applied']}개")
    if not s["servers"]:
        print("⚠ 차단 서버가 뜬 뒤로 목록을 가져간 서버가 없음. 막으라고 해도 막히지 않는다")


def by_hand(action: str, ip: str, sec: str = "3600") -> int:
    code, body = api("PUT", f"/blocks/{ip}?sec={sec}") if action == "block" else api("DELETE", f"/blocks/{ip}")
    print({200: "막음" if action == "block" else "풂", 409: body.get("error"), 400: f"IP 를 읽을 수 없음: {ip}"}.get(code, f"실패 {code}"), ip)
    return int(code != 200)


if __name__ == "__main__":
    command, *rest = sys.argv[1:] or [""]
    jobs = {"up": up, "down": down, "check": check, "open": open_, "expire": expire, "reboot": reboot, "reverse": reverse, "rules": rules, "list": show, "web": web, "web-down": web_down}
    if command in ("block", "unblock") and rest:
        sys.exit(by_hand(command, *rest))
    if command not in jobs:
        sys.exit(__doc__)
    sys.exit(jobs[command]())
