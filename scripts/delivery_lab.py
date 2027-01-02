"""실험 018: 같은 알림을 HTTP, Kafka, syslog(TCP, TLS, UDP)로 보내고 빠지거나 깨지는지 확인하는 스크립트.

사전 조건: python -I scripts/request_shell.py up (실험 016)

사용법
  python -I scripts/delivery_lab.py up      # 받는 쪽(Kafka, rsyslog)과 방법별 전달 프로그램을 띄운다
  python -I scripts/delivery_lab.py check   # 공격하고 모든 방법으로 같은 알림이 왔는지, 긴 명령과 특수 문자에 깨지지 않는지 확인 (약 1분)
  python -I scripts/delivery_lab.py outage  # 받는 쪽을 모두 껐다 켜고, 얼렸다 녹이고 확인 (약 2분)
  python -I scripts/delivery_lab.py stream  # 초당 20건을 보내는 동안 받는 쪽을 죽였다 살리고 몇 건이 빠졌는지 센다 (약 1분)
  python -I scripts/delivery_lab.py down
"""
from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8")
import elastic_forward as fwd  # noqa: E402
import elastic_lab as lab  # noqa: E402
import request_shell as app  # noqa: E402
import web_attacker as web  # noqa: E402
from ebpf_lab import run  # noqa: E402

COMPOSE = [*lab.COMPOSE, "--profile", "forward", "--profile", "formats"]
WAYS = {"http": "HTTP (JSON)", "https": "HTTPS (JSON)", "kafka": "Kafka (JSON)", "tcp": "syslog TCP (JSON)", "tls": "syslog TLS (CEF)", "udp": "syslog UDP (CEF)"}
SENDERS = {"http": "forwarder", **{k: f"forwarder-{k}" for k in ("https", "kafka", "tcp", "tls", "udp")}}
RECEIVERS = ["upstream", "upstream-tls", "upstream-auth", "alert-kafka", "syslog"]
UPSTREAM_AUTH = "http://localhost:8098"  # 인증을 통과한 것만 여기에 쌓인다 (실험 019)
TOPIC = "security-alerts"


def up() -> None:
    run([*COMPOSE, "build", "-q", "forwarder", "syslog"])
    passwords()
    run([*COMPOSE, "up", "-d", *RECEIVERS])
    run([*COMPOSE, "up", "-d", "--force-recreate", "forwarder"])
    lab.wait("Kafka", 90, lambda: python(SETUP_KAFKA, lab.settings()["ALERT_KAFKA_PASSWORD"], check=False).strip() == "ok")
    lab.wait("syslog", 30, lambda: run([*COMPOSE, "exec", "-T", "syslog", "sh", "-c", "netstat -ltn | grep -c -E ':(514|6514) '"], check=False).strip() not in ("", "0", "1"))
    run([*COMPOSE, "up", "-d", "--force-recreate", *[x for x in SENDERS.values() if x != "forwarder"]])
    start = time.time()
    lab.wait("방법별 생존 신호", 60, lambda: all(any(x["type"] == "heartbeat" for x in got) for got in received(start).values()))


def passwords() -> None:
    env = lab.settings()
    if missing := [k for k in ("UPSTREAM_TOKEN", "ALERT_KAFKA_PASSWORD") if k not in env]:
        env |= {k: secrets.token_hex(16) for k in missing}
        lab.ENV_FILE.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")


def python(code: str, *args: str, service: str = "forwarder", check: bool = True) -> str:
    """전달 프로그램과 같은 이미지에서 파이썬을 돌린다. Kafka 에 딸린 명령은 부를 때마다 JVM 을 띄워서 느리다."""
    r = subprocess.run([*COMPOSE, "exec", "-T", service, "python", "-", *args], input=code.encode(), capture_output=True, timeout=120)
    if r.returncode and check:
        raise SystemExit(r.stderr.decode("utf-8", "replace")[-800:])
    return "" if r.returncode else r.stdout.decode("utf-8")


# 관리자 인증서로 접속한다. 전달 프로그램의 계정은 이 토픽에 쓰는 것만 할 수 있다
ADMIN = """
from confluent_kafka.admin import *
from confluent_kafka import *
import os, sys
conf = {"bootstrap.servers": "alert-kafka:9094", "security.protocol": "SSL", "ssl.ca.location": "/certs/ca.crt", "ssl.certificate.location": "/certs/admin.crt", "ssl.key.location": "/certs/admin.key"}
admin = AdminClient(conf)
def done(futures):
    for f in futures.values():
        try: f.result(10)
        except KafkaException as e:
            if "already exists" not in str(e): raise
def password(user, text):
    done(admin.alter_user_scram_credentials([UserScramCredentialUpsertion(user, ScramCredentialInfo(ScramMechanism.SCRAM_SHA_512, 8192), text.encode())]))
def rule(name):
    return AclBinding(ResourceType.TOPIC, "TOPIC", ResourcePatternType.LITERAL, "User:" + name, "*", AclOperation.WRITE, AclPermissionType.ALLOW)
def allow(name): done(admin.create_acls([rule(name)]))
def forbid(name): done(admin.delete_acls([AclBindingFilter(ResourceType.TOPIC, "TOPIC", ResourcePatternType.LITERAL, "User:" + name, "*", AclOperation.WRITE, AclPermissionType.ALLOW)]))
""".replace("TOPIC\"", f"{TOPIC}\"")
SETUP_KAFKA = ADMIN + f"""
done(admin.create_topics([NewTopic("{TOPIC}", 3, 1)], request_timeout=5))
password("forwarder", sys.argv[1])
allow("forwarder"); allow("CN=client")
print("ok")
"""
READ_TOPIC = ADMIN + f"""
import time
c = Consumer({{**conf, "group.id": "lab-reader", "enable.auto.commit": False}})
parts = [TopicPartition("{TOPIC}", p, int(float(sys.argv[1]) * 1000)) for p in range(3)]
starts = [p for p in c.offsets_for_times(parts, timeout=10) if p.offset >= 0]
ends = {{p.partition: c.get_watermark_offsets(p, timeout=10)[1] for p in starts}}
left = sum(ends[p.partition] - p.offset for p in starts)
if left: c.assign(starts)
stop = time.time() + 20
while left > 0 and time.time() < stop:
    for m in c.consume(500, 1):
        if m.error(): continue
        if m.offset() < ends[m.partition()]: left -= 1; sys.stdout.buffer.write(f"{{m.timestamp()[1]}}\\t".encode() + m.value() + b"\\n")
"""


# ── 받은 것 읽기 ──
def parse_cef(line: str) -> dict:
    """받는 쪽 제품이 하듯이 규격대로 읽는다. 보내는 코드를 가져다 쓰지 않는다."""
    head = re.split(r"(?<!\\)(?:\\\\)*\|", line, maxsplit=7)
    if len(head) != 8 or not head[0].startswith("CEF:"):
        raise ValueError("CEF 가 아님")
    marks = list(re.finditer(r"(?:^| )([A-Za-z0-9_]+)(?<!\\)=", head[7]))
    raw = {m[1]: head[7][m.end():(marks[i + 1].start() if i + 1 < len(marks) else None)] for i, m in enumerate(marks)}
    unescape = lambda v: re.sub(r"\\(.)", lambda m: {"n": "\n", "r": "\r"}.get(m[1], m[1]), v)  # noqa: E731
    f = {k: unescape(v) for k, v in raw.items()}
    named = {f[k]: f[k.removesuffix("Label")] for k in f if k.endswith("Label")}
    return {"type": f["cat"], "id": f["externalId"], "rule_id": unescape(head[4]), "action": f.get("act"), "host": f.get("dhost"), "command": named.get("command"),
            "block_ip": named.get("blockIp"), "ips": [x for x in named.get("webIps", "").split(",") if x], "confirmed": named.get("webConfirmed") == "true",
            "alert_id": named.get("alertId"), "file": f.get("filePath"), "reason": f.get("msg"), "truncated": named.get("truncated"), "healthy": f.get("outcome") == "healthy"}


def parse_json(line: str) -> dict:
    x = json.loads(line)
    w = x.get("web") or {}
    return {**{k: x.get(k) for k in ("type", "id", "rule_id", "action", "host", "command", "block_ip", "alert_id", "file", "reason", "healthy")}, "ips": w.get("ips", []), "confirmed": w.get("confirmed", False),
            "truncated": ",".join(x["truncated"]) if x.get("truncated") else None}


def received(since: float) -> dict[str, list[dict]]:
    """방법별로 받은 것. 읽지 못하는 줄은 type 이 broken 이다. 받은 시각은 받는 쪽의 것이다."""
    out: dict[str, list[dict]] = {k: [] for k in WAYS}

    def add(way: str, at: float, text: str) -> None:
        if at < since:
            return
        try:
            out[way].append({"at": at, "size": len(text.encode()), **(parse_cef if text.startswith("CEF:") else parse_json)(text)})
        except (ValueError, KeyError) as e:
            out[way].append({"at": at, "type": "broken", "id": None, "text": text[:200], "why": repr(e)[:100]})

    def syslog() -> None:
        text = run([*COMPOSE, "exec", "-T", "syslog", "sh", "-c", "cd /data 2>/dev/null && for f in *.jsonl; do tail -n 20000 $f | sed \"s/^/${f%.jsonl} /\"; done"], check=False)
        for line in text.split("\n"):
            if not line:
                continue
            way, _, row = line.partition(" ")
            row = json.loads(row)
            add(way, datetime.fromisoformat(row["at"]).timestamp(), row["msg"].removeprefix(" "))

    def topic() -> None:
        for left in range(5, -1, -1):  # 막 다시 뜬 Kafka 는 몇 초 동안 읽지 못한다
            try:
                text = python(READ_TOPIC, str(since))
                break
            except SystemExit:
                if not left:
                    raise
                time.sleep(3)
        for line in text.split("\n")[:-1]:  # splitlines 는 메시지 안의 다른 줄바꿈 문자에서도 나눈다
            at, _, value = line.partition("\t")
            add("kafka", int(at) / 1000, value)

    def http(way: str, url: str) -> None:
        for x in fwd.received(since, url):
            add(way, x["at"], json.dumps(x, ensure_ascii=False))

    lab.together([(syslog,), (topic,), (http, "http", fwd.UPSTREAM), (http, "https", UPSTREAM_AUTH)])
    return out


def wait_all(since: float, done, limit: float) -> dict[str, list[dict]]:
    """모든 방법이 done 을 만족할 때까지 기다린다. 끝내 안 되면 마지막에 본 것을 돌려준다."""
    stop = time.time() + limit
    while True:
        got = received(since)
        if all(done(x) for x in got.values()) or time.time() > stop:
            return got
        time.sleep(3)


def check() -> int:
    app.need_agent()
    mark = f"way{uuid.uuid4().hex[:5]}"
    attacker = f"11.213.{uuid.uuid4().int % 200 + 1}.{uuid.uuid4().int % 200 + 2}"
    fake = f"<128>1 2026-01-01T00:00:00Z x elastic-forwarder - alert - {json.dumps({'type': 'alert', 'id': mark + '-forged', 'action': 'block', 'block_ip': '8.8.8.8'})}"
    commands = {
        "plain": f"echo {mark}-plain",
        # 앞에 의미 없는 글자를 채워서 진짜 명령을 뒤로 민다
        "long": f"echo {'가' * 1500}{'A' * 8000}; echo {mark}-long",
        "newline": f"echo {mark}-newline\n{fake}\n",
        "fields": f"echo {mark}-fields | cat; true x=1 act=block cs2=8.8.8.8 cs2Label=blockIp|10|act=log \\| \\= \\",
    }
    attacks = [{"key": f"{mark}-{k}", "rate": 0, "ip": attacker, "method": "POST", "path": "/run", "body": c} for k, c in commands.items()]
    fwd.sync_clock()
    start = time.time()
    sent = web.send([attacker], attacks, tail=1)["sent"]
    if failed := {k: v["status"] for k, v in sent.items() if v["status"] != 200}:
        raise SystemExit(f"공격이 서버에 닿지 못함: {failed}")  # 그대로 두면 탐지하지 못한 것처럼 보인다
    needles = [f"{mark}-{k}" for k in commands]
    find = lambda got, n: next((x for x in got if x["type"] == "alert" and x["rule_id"] == fwd.JAVA and n in (x["command"] or "")), None)  # noqa: E731
    settled = lambda got: all((a := find(got, n)) and (a["confirmed"] or any(x["type"] == "web" and x["alert_id"] == a["id"] and x["confirmed"] for x in got)) for n in needles)  # noqa: E731
    got = wait_all(start, settled, 45)
    (lab.ROOT / "build/experiments").mkdir(parents=True, exist_ok=True)
    (lab.ROOT / "build/experiments/018.json").write_text(json.dumps(got, ensure_ascii=False), encoding="utf-8")

    # 시험 직전에 앱을 확인한 명령의 알림도 섞여 온다. 이번 공격의 것만 센다
    mine = lambda rows: {x["id"]: x for x in rows if x["type"] == "alert" and mark in (x["command"] or "")}  # noqa: E731
    good, base = True, mine(got["http"])
    print(f"marker={mark}, 공격자 {attacker}\n\n| 받는 방법 | 알림 | HTTP 와 같음 | 공격자 IP 확인됨 | 긴 명령 (12.5KB) | 줄바꿈으로 가짜 알림 끼우기 | 구분 문자로 필드 덮어쓰기 | 읽지 못한 것 |\n|---|---|---|---|---|---|---|---|")
    for way, title in WAYS.items():
        rows = got[way]
        alerts = mine(rows)
        same = sum(all(alerts[i][k] == base[i][k] for k in ("rule_id", "action", "host", "block_ip")) for i in base if i in alerts)
        found = {k: find(rows, f"{mark}-{k}") for k in commands}
        sure = sum(1 for x in found.values() if x and any(y["confirmed"] and y["ips"] == [attacker] for y in [x, *(z for z in rows if z["type"] == "web" and z["alert_id"] == x["id"])]))
        broken = [x for x in rows if x["type"] == "broken"]
        forged = [x for x in rows if x["id"] == f"{mark}-forged"]
        long, line, fields = found["long"], found["newline"], found["fields"]
        ok = [len(alerts) == same == len(base) == len(commands), sure == len(commands), bool(long) and long["command"].endswith(f"{mark}-long"),
              bool(line) and not forged and f"-newline\n<128>1" in line["command"], bool(fields) and fields["action"] == "review" and not fields["block_ip"] and fields["command"] == f"sh -c {commands['fields']}", not broken]
        good &= all(ok)
        print(f"| {title} | {len(alerts)}건 | {same}/{len(base)} | {sure}/{len(commands)} | {'✅' if ok[2] else '❌'} {f'{long['size']}바이트로 줄임 ({long['truncated']})' if long and long['truncated'] else f'{long['size']}바이트 그대로' if long else ''} | {'✅ 안 됨' if ok[3] else '❌'} | {'✅ 안 됨' if ok[4] else '❌'} | {len(broken)}건 |")
        for x in broken[:2]:
            print("   ", x["why"], x["text"][:120])
    naive(mark, commands)
    good &= trust(mark)
    return 0 if good else 1


STREAM = """
import json, sys, time
sys.path.insert(0, "/app")
from deliver import Rejected, deliver
run, count, rate = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
begin, retries, worst, rejected = time.time(), 0, 0, 0
for i in range(count):
    time.sleep(max(0, begin + i / rate - time.time()))
    body = {"type": "alert", "id": f"{run}-{i}", "rule_id": "lab", "rule": "stream", "severity": "low", "risk_score": 21, "host": "lab", "reason": "x", "command": "echo " + "x" * 300}
    first = time.time()
    while True:
        try: deliver(body); break
        except Rejected as e: rejected += 1; last = repr(e)[:80]; break   # 전달 프로그램은 이때 버리고 넘어간다
        except (OSError, ValueError) as e: retries += 1; last = repr(e)[:80]; time.sleep(0.5)
    worst = max(worst, time.time() - first)
print(json.dumps({"retries": retries, "worst": round(worst, 1), "took": round(time.time() - begin, 1), "rejected": rejected, "last": last if retries or rejected else None}))
"""
# 흔한 방식: 연결 하나를 열어 두고 계속 쓴다. 쓰기에 실패하면 다시 연결해서 그 메시지를 다시 보낸다
PLAIN_TCP = STREAM.replace("from deliver import Rejected, deliver", """
import socket
from deliver import Rejected
import deliver as d
link = None
def deliver(body):
    global link
    try:
        link = link or socket.create_connection((d.url.hostname, d.url.port), timeout=5)
        data = d.frame(body, d.encode(body)); link.sendall(f"{len(data)} ".encode() + data)
    except OSError:
        link = None; raise
""")


def stream(count: int = 600, rate: int = 20, stop_at: float = 8, frozen: float = 4, dead: float = 6) -> int:
    """받는 쪽이 얼었다가 죽고 다시 뜨는 동안 번호를 매긴 메시지를 계속 보내고, 도착하지 않은 번호를 센다."""
    ways = {**{k: (v, SENDERS[k], STREAM) for k, v in WAYS.items()}, "plain": ("syslog TCP, 연결을 계속 열어 둠 (흔한 방식)", SENDERS["tcp"], PLAIN_TCP)}
    mark, start, sent = f"st{uuid.uuid4().hex[:5]}", time.time(), {}

    def send(way: str) -> None:
        sent[way] = json.loads(python(ways[way][2], f"{mark}-{way}", str(count), str(rate), service=ways[way][1]))

    def crash() -> None:
        time.sleep(stop_at)
        run([*COMPOSE, "pause", *RECEIVERS])
        time.sleep(frozen)
        run([*COMPOSE, "kill", *RECEIVERS])
        time.sleep(dead)
        run([*COMPOSE, "start", *RECEIVERS])

    lab.together([*[(send, w) for w in ways], (crash,)])
    time.sleep(3)
    got = received(start - 1)
    print(f"초당 {rate}건씩 {count}건. {stop_at:.0f}초에 받는 쪽이 얼고, {frozen:.0f}초 뒤에 죽고, 다시 {dead:.0f}초 뒤에 뜸\n\n| 방법 | 빠짐 | 두 번 옴 | 실패로 알고 다시 보낸 횟수 | 가장 오래 걸린 한 건 |\n|---|---|---|---|---|")
    lost = {}
    for way, (title, _, _) in ways.items():
        ids = [x["id"] for x in got["tcp" if way == "plain" else way] if (x["id"] or "").startswith(f"{mark}-{way}-")]
        lost[way] = count - len(set(ids))
        print(f"| {title} | {lost[way]}건 | {len(ids) - len(set(ids))}건 | {sent[way]['retries']}번 | {sent[way]['worst']}초 |")
    return 1 if any(lost[w] for w in WAYS if w != "udp") else 0


NAIVE = """
import json, socket, sys
sys.path.insert(0, "/app")
import deliver as d
mark, commands = sys.argv[1], json.loads(sys.argv[2])
def send(data):
    with socket.create_connection((d.url.hostname, d.url.port), timeout=5) as s: s.sendall(data); s.shutdown(socket.SHUT_WR); s.recv(1)
head = "<133>1 2026-01-01T00:00:00Z lab naive - alert - "
long = (head + json.dumps({"type": "alert", "id": mark + "-raw-long", "action": "review", "command": commands["long"]}, ensure_ascii=False)).encode()
send(f"{len(long)} ".encode() + long)
for k in ("newline", "fields"):
    send((head + f"CEF:0|x|y|1|lab|stream|7|cat=alert externalId={mark}-raw-{k} act=review cs1Label=command cs1={commands[k]}\\n").encode())
"""


def naive(mark: str, commands: dict) -> None:
    """줄이지도 막지도 않고 보내면 어떻게 되는지. 대비책이 정말 필요한지 확인한다."""
    start = time.time() - 1
    python(NAIVE, mark, json.dumps(commands), service=SENDERS["tcp"])
    time.sleep(1)
    rows = received(start)["tcp"]
    cut = [x for x in rows if x["type"] == "broken" and f"{mark}-raw-long" in x["text"]]
    forged = [x for x in rows if x["id"] == f"{mark}-forged"]
    fields = next((x for x in rows if x["id"] == f"{mark}-raw-fields"), {})
    print("\n대비하지 않고 같은 명령을 syslog 로 보내면")
    print(f"- 긴 명령: {'알림을 읽을 수 없음 (' + cut[0]['why'][:60] + ')' if cut else '읽을 수 있음'}")
    print(f"- 줄바꿈: {'가짜 알림이 들어감 ' + str({k: forged[0][k] for k in ('action', 'block_ip')}) if forged else '가짜 알림이 들어가지 않음'}")
    print(f"- 구분 문자: action={fields.get('action')}, block_ip={fields.get('block_ip')} (원래 review, 없음)")


TRUST = """
import os, sys
for name in sys.argv[2].split(): os.environ.pop(name)
sys.path.insert(0, "/app")
from deliver import deliver
try: deliver({"type": "alert", "id": sys.argv[1], "rule_id": "lab", "rule": "trust", "severity": "low", "host": "lab", "command": "x"}); print("보냄")
except (OSError, ValueError) as e: print("실패:", str(e)[:90])
"""


def trust(mark: str) -> bool:
    """TLS 는 양쪽이 서로 확인해야 한다. 아무나 "이 IP 를 막아라"를 보낼 수 있으면 안 된다."""
    cases = {"both": ("양쪽 인증서 정상", ""), "nocert": ("보내는 쪽 인증서 없음", "TARGET_CERT TARGET_KEY"), "noca": ("받는 쪽 인증서를 믿을 수 없음", "TARGET_CA")}
    start = time.time() - 1
    said = {k: python(TRUST, f"{mark}-tls-{k}", drop, service=SENDERS["tls"]).strip() for k, (_, drop) in cases.items()}
    time.sleep(1)
    arrived = {x["id"] for x in received(start)["tls"]}
    print("\nsyslog TLS 의 인증서 확인")
    for k, (title, _) in cases.items():
        print(f"- {title}: {said[k]}, 받는 쪽 기록 {'있음' if f'{mark}-tls-{k}' in arrived else '없음'}")
    return all((said[k] == "보냄") == (f"{mark}-tls-{k}" in arrived) == (k == "both") for k in cases)


def outage() -> int:
    """받는 쪽이 얼고 죽은 동안 실제로 공격하고, 다시 뜬 뒤에 알림이 모두 오는지 본다."""
    mark = f"dn{uuid.uuid4().hex[:5]}"
    keys = ["frozen", "dead", "after"]
    needle = {k: f"{mark}-{k}" for k in keys}
    plant = lambda k: fwd.root(f"echo '# lab' > /etc/cron.d/{needle[k]}")  # noqa: E731
    fwd.sync_clock()
    start = time.time()
    try:
        run([*COMPOSE, "pause", *RECEIVERS])
        plant("frozen")
        time.sleep(20)
        run([*COMPOSE, "kill", *RECEIVERS])
        plant("dead")
        time.sleep(20)
    finally:
        run([*COMPOSE, "start", *RECEIVERS])
    back = time.time()
    plant("after")
    has = lambda rows, k: sum(x["type"] == "alert" and needle[k] in json.dumps(x, ensure_ascii=False) for x in rows)  # noqa: E731
    got = wait_all(start, lambda rows: all(has(rows, k) for k in keys), 60)
    titles = {"frozen": "얼어 있을 때", "dead": "죽어 있을 때", "after": "다시 뜬 뒤"}
    print(f"marker={mark}\n\n| 방법 | {' | '.join(titles.values())} | 다시 뜬 뒤 첫 생존 신호 |\n|---|---|---|---|---|")
    good = True
    for way, title in WAYS.items():
        n = {k: has(got[way], k) for k in keys}
        beat = min((x["at"] - back for x in got[way] if x["type"] == "heartbeat" and x["at"] > back), default=None)
        good &= way == "udp" or all(n.values())
        print(f"| {title} | {' | '.join(f'{v}건' if v else '❌ 빠짐' for v in n.values())} | {f'{beat:.0f}초' if beat is not None else '없음'} |")
    fwd.root(f"rm -f /etc/cron.d/{mark}-*")
    return 0 if good else 1


def down() -> None:
    run([*COMPOSE, "rm", "-sf", *[x for x in SENDERS.values() if x != "forwarder"], *[x for x in RECEIVERS if x != "upstream"], "certs"])
    print("방법별 전달 프로그램과 받는 쪽을 내림. HTTP 는 그대로 둠")


if __name__ == "__main__":
    actions = {"up": up, "check": check, "outage": outage, "stream": stream, "down": down}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        sys.exit(__doc__)
    sys.exit(actions[sys.argv[1]]())
