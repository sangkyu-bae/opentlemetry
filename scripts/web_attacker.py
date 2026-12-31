"""실험 015: 웹 앱을 뚫은 공격자의 IP 를 접근 로그에서 찾을 수 있는지 확인하는 스크립트 (stdlib only).

사전 조건: python -I scripts/ebpf_lab.py vm-up → scripts/elastic_lab.py up → scripts/elastic_forward.py up

사용법
  python -I scripts/web_attacker.py up      # VM 에 nginx 를 띄우고 Agent 가 접근 로그를 읽게 한다
  python -I scripts/web_attacker.py check   # 고객 요청을 섞어서 공격하고, 찾아낸 IP 가 맞는지 확인 (약 2분 30초)
"""
from __future__ import annotations

import json
import random
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8")
import elastic_forward as fwd  # noqa: E402
import elastic_lab as lab  # noqa: E402
from ebpf_lab import ALERT_NET, ROOT, SSH, VM_COMPOSE, run, ssh  # noqa: E402

LOG = "/var/log/lab-nginx/access.json"
NGINX = "nginx:1.27-alpine"
RATES = (0, 5, 30)  # 공격하는 동안 고객이 보내는 요청 수 (초당)
CUSTOMERS = 30      # 고객 IP 수
FAKE_IP = fwd.FAKE_IP

# 시험용 컨테이너 안에서 돈다. IP 를 여러 개 붙여 두고 고객과 공격자를 흉내 낸다
TRAFFIC = r'''
import http.client, json, random, subprocess, sys, threading, time
plan = json.loads(sys.argv[1]); target = plan["target"]; stop = threading.Event(); sent = {}; errors = []
for ip in plan["customers"] + [a["ip"] for a in plan["attacks"]] + [a["victim"] for a in plan["attacks"] if "victim" in a]:
    subprocess.run(["ip", "addr", "add", ip + "/16", "dev", "eth0"], check=False, capture_output=True)
def request(ip, method, path, body=None, headers={}, port=80, timeout=90):
    c = http.client.HTTPConnection(target, port, timeout=timeout, source_address=(ip, 0))
    try:
        c.request(method, path, body, headers); return c.getresponse().status
    finally:
        c.close()
def customer(ip):
    try:
        if request(ip, "GET", f"/hello?ms={random.randint(10, 200)}", port=random.choice(plan["ports"])) != 200: errors.append("customer status")
    except Exception as e: errors.append(repr(e)[:80])
def crowd():
    while not stop.is_set():
        if not rate[0]: time.sleep(0.05); continue
        threading.Thread(target=customer, args=(random.choice(plan["customers"]),), daemon=True).start(); count[0] += 1
        time.sleep(random.expovariate(rate[0]))
rate, count = [0], [0]
threading.Thread(target=crowd, daemon=True).start()
def lured(ip, path):  # 공격자가 심은 링크를 피해자의 브라우저가 1초 동안 계속 연다
    for _ in range(40):
        try: request(ip, "GET", path)
        except Exception: pass
        time.sleep(0.02)
def attack(a):
    if "victim" in a: threading.Thread(target=lured, args=(a["victim"], a["link"])).start(); time.sleep(0.3)
    begin = time.time()
    try: status = request(a["ip"], a["method"], a["path"], a["body"].encode() if a.get("body") else None, a.get("headers") or {}, a.get("port", 80))
    except Exception as e: status = repr(e)[:80]
    sent[a["key"]] = {"status": status, "took": round(time.time() - begin, 2)}
threads = []
for a in plan["attacks"]:
    if a["rate"] != rate[0]: rate[0] = a["rate"]; time.sleep(2)
    threads.append(threading.Thread(target=attack, args=(a,))); threads[-1].start(); time.sleep(a.get("gap", random.uniform(0.4, 0.7)))
time.sleep(plan["tail"])  # 10초 뒤에 실행되는 공격이 나올 때까지 고객 요청을 계속 보낸다
stop.set(); [t.join() for t in threads]
print(json.dumps({"sent": sent, "customers": count[0], "errors": errors[:5], "error_count": len(errors)}))
'''


def up() -> None:
    # 실험 016 이 앱에 붙인 Agent 를 뗀다. 이 실험은 접근 로그만으로 찾을 수 있는지 본다
    fwd.root("rm -f /etc/systemd/system/lab-web-jar.service.d/otel.conf; systemctl daemon-reload; systemctl restart lab-web-jar")
    install_nginx()
    install_clock()
    read_access_log()
    lab.wait("접근 로그", 120, lambda: ssh("curl -fsS 127.0.0.1/hello && echo ok") == "ok" and bool(lab.search("logs-lab.web_access-*", [], 1)))


def install_nginx() -> None:
    """이미 받아 둔 Docker 이미지의 파일을 VM 에 풀어서 띄운다. VM 에 패키지를 설치하지 않는다."""
    if ssh("sudo test -x /opt/lab-nginx/usr/sbin/nginx && echo yes", check=False) != "yes":
        cid = run(["docker", "create", NGINX])
        try:
            tar = subprocess.run(["docker", "export", cid], capture_output=True, check=True).stdout
        finally:
            run(["docker", "rm", cid])
        subprocess.run([*VM_COMPOSE, "exec", "-T", "vm", *SSH, "-l", "appuser", "127.0.0.1", "sudo mkdir -p /opt/lab-nginx && sudo tar -xf - -C /opt/lab-nginx"],
                       input=tar, capture_output=True, check=True)
    conf = (ROOT / "infra/elastic/proxy/nginx.conf").read_text(encoding="utf-8")
    fwd.root(f"""mkdir -p /var/log/lab-nginx; cat > /opt/lab-nginx/etc/nginx/nginx.conf <<'CONF'
{conf}
CONF
cat > /etc/systemd/system/lab-nginx.service <<'UNIT'
[Service]
RootDirectory=/opt/lab-nginx
MountAPIVFS=yes
BindPaths=/var/log/lab-nginx:/var/log/nginx
ExecStart=/usr/sbin/nginx -g 'daemon off;'
UNIT
systemctl daemon-reload; systemctl restart lab-nginx""")
    lab.wait("nginx", 20, lambda: ssh("curl -fsS 127.0.0.1/hello && echo ok", check=False) == "ok")


def install_clock() -> None:
    """지금 시각을 인자로 단 프로세스를 15초마다 띄운다. Elastic Defend 가 적은 시각과 비교해서 시계 차이를 잰다."""
    fwd.root(r"""cat > /etc/systemd/system/lab-clock.service <<'UNIT'
[Service]
Type=oneshot
ExecStart=/bin/sh -c 'exec /bin/true lab-clock $$(date +%%s.%%N)'
UNIT
cat > /etc/systemd/system/lab-clock.timer <<'UNIT'
[Timer]
OnActiveSec=1
OnUnitActiveSec=15
AccuracySec=1
UNIT
systemctl daemon-reload; systemctl restart lab-clock.timer""")
    lab.wait("시계 비교", 40, lambda: bool(lab.search("logs-endpoint.events.process-*", [{"term": {"process.args": "lab-clock"}}, {"term": {"process.name": "true"}}], 1)))


def read_access_log(name: str = "web-access", path: str = LOG, before: str = "", processors: str = "") -> None:
    url = f"{lab.KIBANA}/api/fleet/package_policies"
    old = next((x for x in lab.api("GET", f"{url}?perPage=100")["items"] if x["name"] == name), None)
    if old and old["inputs"][0]["streams"][0]["vars"]["paths"]["value"] == [path]:
        return
    version = lab.api("GET", f"{lab.KIBANA}/api/fleet/epm/packages/filestream")["item"]["version"]
    lab.api("PUT" if old else "POST", f"{url}/{old['id']}" if old else url, {"name": name, "policy_ids": [lab.POLICY], "package": {"name": "filestream", "version": version}, "inputs": {
        "filestream-filestream": {"enabled": True, "streams": {"filestream.filestream": {"enabled": True, "vars": {
            "paths": [path], "data_stream.dataset": "lab.web_access", "parsers": before + "- ndjson:\n    target: \"\"\n    overwrite_keys: true\n", "processors": processors,
            # 기본값은 파일이 1024바이트가 될 때까지 읽지 않고, 새 줄이 없으면 10초까지 쉰다. 둘 다 실시간에 맞지 않는다
            "fingerprint": False, "file_identity_native": True, "backoff_init": "1s", "backoff_max": "1s"}}}}}})
    print("접근 로그 연동", name, "추가", flush=True)


def check() -> int:
    mark = f"web{uuid.uuid4().hex[:5]}"
    pool = random.sample([f"11.213.{a}.{b}" for a in range(1, 250) for b in range(2, 250)], 200)
    customers, spare = pool[:CUSTOMERS], iter(pool[CUSTOMERS:])

    def quote(text: str) -> str:
        return "".join(c if c.isalnum() else f"%{ord(c):02X}" for c in text)

    # 요청 주소에 명령이 없는 공격(POST). 시각으로만 찾아야 한다. 부하마다 8번
    attacks = [{"key": f"{mark}-t{rate}x{i}", "rate": rate, "method": "POST", "path": "/run", "how": "time"} for rate in RATES for i in range(8)]
    busy = RATES[-1]
    kinds = {
        "get": ("주소에 명령이 있음 (GET)", "command", lambda c: {"method": "GET", "path": f"/run?{quote(c)}"}),
        "xff": ("같은 공격에 X-Forwarded-For 를 속임", "command", lambda c: {"method": "GET", "path": f"/run?{quote(c)}", "headers": {"X-Forwarded-For": FAKE_IP}}),
        "inject": ("정상 기능에 명령 끼워 넣기", "command", lambda c: {"method": "GET", "path": f"/ping?host=127.0.0.1{quote(';' + c)}"}),
        "raw": ("주소에 깨진 글자, 따옴표, 줄바꿈", "command", lambda c: {"method": "GET", "path": f"/run?{quote(c + ' #')}%FF%FE%22%5C%0A"}),
        "hang": ("20초 동안 응답하지 않음 (POST)", "time", lambda c: {"method": "POST", "path": "/wait", "body": f"{c}; sleep 20"}),
        "stuck": ("nginx 가 끊을 때까지 응답하지 않음 (GET)", "command", lambda c: {"method": "GET", "path": f"/wait?{quote(c + '; sleep 70')}"}),
        "later": ("응답하고 10초 뒤에 실행 (POST)", "wrong", lambda c: {"method": "POST", "path": "/later", "body": c}),
        "frame": ("명령이 적힌 링크를 남이 열게 하고, 자신은 POST 로 공격", "framed", lambda c: {"method": "POST", "path": "/run", "body": c, "link": f"/hello?q={quote(c)}", "victim": next(spare)}),
    }
    attacks += [{"key": f"{mark}-{k}", "rate": busy, "how": how, **make(f"echo {mark}-{k}")} for k, (_, how, make) in kinds.items()]
    # 고객이 정상 기능을 썼을 뿐인데 같은 룰이 울린다. 이 IP 를 막으면 안 된다
    attacks.append({"key": f"{mark}-legit", "rate": busy, "how": "time", "method": "GET", "path": "/ping?host=127.0.0.1"})
    for a in attacks:
        a["ip"] = next(spare)
        if a["path"] == "/run" and a["method"] == "POST":
            a["body"] = f"echo {a['key']}"

    fwd.sync_clock()
    start = time.time()
    traffic = send(customers, attacks)
    print(f"marker={mark}, 고객 요청 {traffic['customers']}건 (IP {CUSTOMERS}개, 실패 {traffic['error_count']}건 {traffic['errors']})", flush=True)
    time.sleep(15)
    Path(ROOT / "build/experiments").mkdir(parents=True, exist_ok=True)
    got = [x for x in fwd.received(start) if x["type"] in ("alert", "web")]
    (ROOT / "build/experiments/015.json").write_text(json.dumps({"attacks": attacks, "traffic": traffic, "got": got}, ensure_ascii=False), encoding="utf-8")
    return judge(mark, attacks, kinds, traffic, got)


def send(customers: list[str], attacks: list[dict], tail: float = 12, ports: tuple = (80,)) -> dict:
    """시험용 컨테이너에서 고객 요청과 공격을 보낸다. 마지막 공격 뒤에도 tail 초 동안 고객 요청을 계속 보낸다."""
    vm, net = run([*VM_COMPOSE, "ps", "-q", "vm"]), f"{ALERT_NET}-ext"
    run(["docker", "network", "create", "--internal", "--subnet", "11.213.0.0/16", net], check=False)
    run(["docker", "network", "connect", "--alias", "alert-vm", net, vm], check=False)
    try:
        out = run(["docker", "run", "--rm", "--init", "-i", "--cap-add", "NET_ADMIN", "--network", net, "python:3.13-alpine", "python", "-c", TRAFFIC,
                   json.dumps({"target": "alert-vm", "customers": customers, "attacks": attacks, "tail": tail, "ports": ports})])
    finally:
        run(["docker", "network", "disconnect", net, vm], check=False)  # 네트워크는 남겨 두고 다음에 다시 쓴다
    return json.loads(out.splitlines()[-1])


def judge(mark: str, attacks: list[dict], kinds: dict, traffic: dict, got: list[dict]) -> int:
    alerts = [x for x in got if x["type"] == "alert" and x["rule_id"] == "lab-java-shell"]
    good, rows = True, {}
    for a in attacks:
        key = a["key"]
        mine = [x for x in alerts if (f"echo {key}" in (x["command"] or "") if not key.endswith("-legit") else x["command"].endswith("-W 1 127.0.0.1"))]
        if not mine:
            print("알림 없음:", key, traffic["sent"].get(key))
            good = False
            continue
        first = mine[0]
        later = [x for x in got if x["type"] == "web" and x["alert_id"] == first["id"]]
        seen = next((x for x in [first, *later] if a["ip"] in x["web"]["ips"]), None)  # 진짜 IP 가 처음 들어온 때
        last = (later or [first])[-1]
        hit = next((x for x in last["web"]["requests"] if x["ip"] == a["ip"]), None)
        rows[key] = {"a": a, "first": first, "last": last, "updates": len(later), "web": last["web"], "hit": hit, "wait": seen["at"] - first["at"] if seen else None,
                     "found": a["ip"] in last["web"]["ips"], "top": last["web"]["ips"][:1] == [a["ip"]]}

    print("\n| 고객 요청 | 공격 | 진짜 IP 가 후보에 있음 | 후보가 진짜 IP 하나뿐 | 첫 번째 후보가 진짜 | 후보 IP 수 (최소 / 중앙 / 최대) |\n|---|---|---|---|---|---|")
    for rate in RATES:
        r = [x for k, x in rows.items() if k.startswith(f"{mark}-t{rate}x")]
        n = sorted(len(x["web"]["ips"]) for x in r)
        print(f"| 초당 {rate}건 | {len(r)} | {sum(x['found'] for x in r)} | {sum(x['web']['ips'] == [x['a']['ip']] for x in r)} | {sum(x['top'] for x in r)} | {n[0]} / {n[len(n) // 2]} / {n[-1]} |")
        good &= len(r) == 8 and all(x["found"] and x["web"]["how"] == "time" for x in r)

    print(f"\n고객 요청 초당 {RATES[-1]}건일 때\n| 공격 | 찾은 방법 | 찾은 IP | 진짜 IP | 진짜 IP 가 알림보다 늦게 온 시간 | 예상대로 |\n|---|---|---|---|---|---|")
    for k, (title, how, _) in {**kinds, "legit": ("정상 기능을 쓴 고객", "time", None)}.items():
        x = rows.get(f"{mark}-{k}")
        if not x:
            continue
        w = x["web"]
        ok = {"command": w["how"] == "command" and w["ips"] == [x["a"]["ip"]], "time": w["how"] == "time" and x["found"], "wrong": w["how"] != "command" and not x["found"], "framed": w["how"] == "command" and w["ips"] == [x["a"].get("victim")]}[how]
        good &= ok
        shown = w["ips"][0] if len(w["ips"]) == 1 else f"후보 {len(w['ips'])}개"
        print(f"| {title} | {w['how']} | {shown} | {'맞음' if w['ips'] == [x['a']['ip']] else '후보에 있음' if x['found'] else '**남의 IP**' if how == "framed" else '**없음**'} | {"-" if x["wait"] is None else f"{x['wait']:.0f}초"} | {'✅' if ok else '❌'} |")
    gaps = sorted(x["hit"]["gap_sec"] for x in rows.values() if x["hit"])
    print("\nDefend 시계 차이(전달 프로그램이 잰 값, 초):", sorted({x["web"]["clock_offset_sec"] for x in rows.values()}, key=str))
    print(f"요청을 받고 셸이 뜰 때까지 (서로 다른 로그의 시각 차이): {gaps[0]} ~ {gaps[-1]}초, 중앙 {gaps[len(gaps) // 2]}초")
    wrong = [x for x in got if x.get("block_ip") and x["type"] == "web" or x.get("block_ip") and x.get("rule_id") in fwd.RULES["web"]["lookup"]]
    print("막으라고 한 IP:", sorted({x["block_ip"] for x in wrong}) or "없음")
    good &= not wrong
    return 0 if good else 1


if __name__ == "__main__":
    actions = {"up": up, "check": check}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        sys.exit(__doc__)
    sys.exit(actions[sys.argv[1]]())
