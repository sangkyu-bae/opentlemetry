"""실험 019: 윗단의 인증이 실패할 때 알림이 사라지지 않는지 확인하는 스크립트.

사전 조건: python -I scripts/delivery_lab.py up (실험 018)

사용법
  python -I scripts/delivery_auth.py check    # 토큰, 인증서, 비밀번호, 권한을 하나씩 깨뜨렸다가 고친다 (약 1분)
  python -I scripts/delivery_auth.py outage   # 인증이 풀린 동안 실제로 공격하고, 되살린 뒤에 모두 오는지 본다 (약 1분)
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8")
import delivery_lab as d  # noqa: E402
import elastic_forward as fwd  # noqa: E402
import elastic_lab as lab  # noqa: E402
from ebpf_lab import run  # noqa: E402

# 전달 프로그램의 send() 를 그대로 부른다. 줄 하나를 받을 때마다 한 단계씩 나아간다
PROBE = '''
import contextlib, io, json, os, sys, time
case = json.loads(sys.argv[1])
for k, v in case["env"].items():
    os.environ.pop(k, None)
    if v is not None: os.environ[k] = v
sys.path.insert(0, case["app"])
def attempt(n):
    import forward
    body = {"type": "alert", "id": f"{case['key']}-{n}", "rule_id": "lab", "rule": "auth", "severity": "low", "risk_score": 21, "host": "lab", "action": "review", "reason": "auth", "command": "x" * case["size"]}
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out): forward.send(body)
    except forward.ERRORS as e: return "실패", forward.reason(e)
    return ("버림" if "버림" in out.getvalue() else "보냄"), out.getvalue().strip()[9:]
for line in sys.stdin:
    n, limit = line.split(); stop = time.time() + float(limit); begin = time.time()
    while True:
        try: result, why = attempt(n)
        except BaseException as e: result, why = "죽음", repr(e)[:200]
        if result == "보냄" or time.time() > stop: break
        time.sleep(0.5)
    print(json.dumps({"result": result, "why": why, "sec": round(time.time() - begin, 1)}), flush=True)
'''
CERT = {"TARGET_CERT": "/tmp/CASE.crt", "TARGET_KEY": "/tmp/CASE.key"}
NGINX, KAFKA_PORT = "upstream-tls", "9092"


def sh(service: str, script: str) -> None:
    run([*d.COMPOSE, "exec", "-T", service, "sh", "-c", script])


def put_cert(service: str, key: str, name: str) -> None:
    sh(service, f"cp /certs/{name}.key /tmp/{key}.key && cp /certs/{name}.crt /tmp/{key}.crt")


def admin(code: str) -> None:
    d.python(d.ADMIN + code + "\n", lab.settings()["ALERT_KAFKA_PASSWORD"])


def kafka_conf(**change: str | None) -> dict:
    conf = {"security.protocol": "SASL_SSL", "sasl.mechanism": "SCRAM-SHA-512", "sasl.username": "probe", "sasl.password": lab.settings()["ALERT_KAFKA_PASSWORD"], "ssl.ca.location": "/certs/ca.crt"}
    conf |= {k.replace("__", "."): v for k, v in change.items()}
    return {"KAFKA_CONF": ";".join(f"{k}={v}" for k, v in conf.items() if v)}


def cases() -> dict[str, list[dict]]:
    """want: 깨졌을 때 나와야 하는 결과. fix 가 있으면 고친 뒤에는 다시 띄우지 않아도 보내져야 한다."""
    https = [
        {"key": "ok", "title": "정상 (토큰, 양쪽 인증서)", "want": "보냄"},
        {"key": "token", "title": "토큰이 틀림 (401)", "env": {"TARGET_AUTH": "Bearer wrong"}, "want": "실패"},
        {"key": "revoked", "title": "토큰의 권한이 빠짐 (403)", "first": True, "break": lambda: sh(NGINX, "touch /tmp/revoked"), "want": "실패", "fix": lambda: sh(NGINX, "rm /tmp/revoked")},
        {"key": "login", "title": "로그인 화면으로 넘김 (302)", "first": True, "break": lambda: sh(NGINX, "touch /tmp/login"), "want": "실패", "fix": lambda: sh(NGINX, "rm /tmp/login")},
        {"key": "expired", "title": "보내는 쪽 인증서가 만료됨", "env": CERT, "break": lambda: put_cert("forwarder-https", "expired", "client-expired"), "want": "실패",
         "fix": lambda: put_cert("forwarder-https", "expired", "client")},
        {"key": "nocert", "title": "보내는 쪽 인증서가 없음", "env": {"TARGET_CERT": None}, "want": "실패"},
        {"key": "otherca", "title": "받는 쪽: 믿을 수 없는 기관의 인증서", "env": {"TARGET_CA": "/certs/other-ca.crt"}, "want": "실패"},
        {"key": "oldserver", "title": "받는 쪽: 만료된 인증서", "env": {"TARGET_URL": "https://upstream-tls:8444/alerts"}, "want": "실패"},
        {"key": "name", "title": "받는 쪽: 다른 이름의 인증서", "env": {"TARGET_URL": "https://wrong-name-tls:8443/alerts"}, "want": "실패"},
        {"key": "big", "title": "이 알림만 너무 큼 (413)", "size": 100_000, "want": "버림"},
    ]
    plain = {"KAFKA_CONF": kafka_conf(sasl__mechanism="PLAIN", sasl__username="forwarder")["KAFKA_CONF"]}
    mtls = {"TARGET_URL": "kafka://alert-kafka:9094/" + d.TOPIC}
    only_cert = lambda path: {**mtls, **kafka_conf(security__protocol="SSL", sasl__mechanism=None, sasl__username=None, sasl__password=None, ssl__certificate__location=f"{path}.crt", ssl__key__location=f"{path}.key")}  # noqa: E731
    kafka = [
        {"key": "ok", "title": "정상 (SCRAM-SHA-512)", "env": kafka_conf(), "want": "보냄"},
        {"key": "plain", "title": "정상 (PLAIN)", "env": plain, "want": "보냄"},
        {"key": "mtls", "title": "정상 (인증서)", "env": only_cert("/certs/client"), "want": "보냄"},
        {"key": "password", "title": "비밀번호가 바뀜", "env": kafka_conf(), "break": lambda: admin('password("probe", "changed")'), "want": "실패", "fix": lambda: admin('password("probe", sys.argv[1])')},
        {"key": "acl", "title": "쓰기 권한이 빠짐", "env": kafka_conf(), "first": True, "break": lambda: admin('forbid("probe")'), "want": "실패", "fix": lambda: admin('allow("probe")')},
        {"key": "expired", "title": "보내는 쪽 인증서가 만료됨", "env": only_cert("/tmp/CASE"), "break": lambda: put_cert("forwarder-kafka", "expired", "client-expired"), "want": "실패",
         "fix": lambda: put_cert("forwarder-kafka", "expired", "client")},
        {"key": "otherca", "title": "받는 쪽: 믿을 수 없는 기관의 인증서", "env": kafka_conf(ssl__ca__location="/certs/other-ca.crt"), "want": "실패"},
        {"key": "name", "title": "받는 쪽: 다른 이름의 인증서", "env": {**kafka_conf(), "TARGET_URL": f"kafka://wrong-name:{KAFKA_PORT}/{d.TOPIC}"}, "want": "실패"},
    ]
    return {"https": https, "kafka": kafka}


def check(app: str = "/app") -> int:
    mark, start = f"au{uuid.uuid4().hex[:5]}", time.time()
    admin('password("probe", sys.argv[1]); allow("probe")')
    sh(NGINX, "rm -f /tmp/revoked /tmp/login")
    plan, leaked = cases(), []
    hidden = [lab.settings()[k] for k in ("UPSTREAM_TOKEN", "ALERT_KAFKA_PASSWORD")]

    def walk(way: str) -> None:
        for case in plan[way]:
            key = f"{mark}-{way}-{case['key']}"
            env = {k: v and v.replace("CASE", case["key"]) for k, v in case.get("env", {}).items()}
            spec = json.dumps({"key": key, "env": env, "size": case.get("size", 10), "app": app})
            errors = tempfile.TemporaryFile()  # Kafka 의 오류 기록이 많아서 파이프로 받으면 가득 차서 멈춘다
            p = subprocess.Popen([*d.COMPOSE, "exec", "-T", d.SENDERS[way], "python", "-B", "-c", PROBE, spec], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, text=True, encoding="utf-8")

            def step(name: str, limit: float) -> dict:
                print(name, limit, file=p.stdin, flush=True)
                return json.loads(p.stdout.readline() or '{"result": "죽음", "why": "프로그램이 끝남", "sec": 0}')

            case["steps"] = {}
            try:
                if case.get("first"):
                    case["steps"]["before"] = step("before", 15)
                case.get("break", lambda: None)()
                try:
                    case["steps"]["broken"] = step("broken", 0)
                finally:
                    case.get("fix", lambda: None)()
                if "fix" in case:
                    case["steps"]["fixed"] = step("fixed", 15)
            finally:
                p.communicate(timeout=30)
                errors.seek(0)
                err = errors.read().decode("utf-8", "replace")
                leaked.extend(x for x in hidden if x in err or x in json.dumps(case["steps"]))

    lab.together([(walk, way) for way in plan])
    time.sleep(1)
    got = d.received(start - 1)
    web = run([*d.COMPOSE, "logs", "--no-log-prefix", "--since", f"{time.time() - start + 5:.0f}s", NGINX], check=False)
    good = not leaked
    for way in plan:
        arrived = {x["id"] for x in got[way]}
        print(f"\n{d.WAYS[way]}\n\n| 상황 | 깨졌을 때 | 받는 쪽 | 고친 뒤 | |\n|---|---|---|---|---|")
        for case in plan[way]:
            key, s = f"{mark}-{way}-{case['key']}", case["steps"]
            b, f = s["broken"], s.get("fixed")
            true = all((x["result"] == "보냄") == (f"{key}-{name}" in arrived) for name, x in s.items())  # "보냄"이면 정말 있어야 하고, 아니면 없어야 한다
            ok = true and b["result"] == case["want"] and (not f or f["result"] == "보냄") and s.get("before", {"result": "보냄"})["result"] == "보냄"
            good &= ok
            print(f"| {case['title']} | {b['result']}{'' if b['result'] == '보냄' else ': ' + b['why'].replace('|', '/')[:150]} | {'있음' if f'{key}-broken' in arrived else '없음'} | {f'{f['result']} ({f['sec']}초)' if f else '-'} | {'✅' if ok else '❌'} |")
    stray = sorted({x for x in web.splitlines() if x.startswith(("8444 ", "8445 "))})
    print(f"\n믿을 수 없는 서버나 로그인 화면으로 간 요청: {stray or '없음'}\n기록에 남은 토큰이나 비밀번호: {len(leaked)}건")
    return 0 if good and not stray else 1


def outage() -> int:
    """인증이 풀린 동안 실제로 공격한다. 전달 프로그램은 다시 띄우지 않는다."""
    mark, ways = f"ao{uuid.uuid4().hex[:5]}", ("https", "kafka")
    keys = {"login": "로그인 화면으로 넘김 / 쓰기 권한이 빠짐", "revoked": "토큰 권한이 빠짐 (403) / 쓰기 권한이 빠짐", "after": "되살린 뒤"}
    plant = lambda k: fwd.root(f"echo '# lab' > /etc/cron.d/{mark}-{k}")  # noqa: E731
    has = lambda rows, k: [x for x in rows if x["type"] == "alert" and f"{mark}-{k}" in json.dumps(x, ensure_ascii=False)]  # noqa: E731
    fwd.sync_clock()
    start = time.time()
    try:
        sh(NGINX, "touch /tmp/login")
        admin('forbid("forwarder")')
        plant("login")
        time.sleep(20)
        sh(NGINX, "touch /tmp/revoked; rm /tmp/login")
        plant("revoked")
        time.sleep(20)
        early = d.received(start)
    finally:
        sh(NGINX, "rm -f /tmp/login /tmp/revoked")
        admin('allow("forwarder")')
    back = time.time()
    plant("after")
    everything = lambda rows: all(has(rows, k) for k in keys)  # noqa: E731
    stop = time.time() + 60
    while not all(everything(got[w]) for got in [d.received(start)] for w in ways) and time.time() < stop:
        time.sleep(2)
    got, good = d.received(start), True
    print(f"marker={mark}\n\n| 공격한 때 | {' | '.join(d.WAYS[w] for w in ways)} |\n|---|---|---|")
    for k, title in keys.items():
        cells = []
        for w in ways:
            rows = has(got[w], k)
            good &= bool(rows) and (k == "after" or not has(early[w], k))  # 막아 둔 동안 왔으면 제대로 막지 못한 것이다
            cells.append(f"{len(rows)}건, 되살리고 {rows[0]['at'] - back:.0f}초 뒤" if rows else "❌ 빠짐")
        print(f"| {title} | {' | '.join(cells)} |")
    for w in ways:
        beats = sorted(x["at"] for x in got[w] if x["type"] == "heartbeat")
        gap = max((b - a for a, b in zip(beats, beats[1:])), default=None)
        print(f"{d.WAYS[w]}: 생존 신호가 가장 오래 끊긴 시간 {gap and round(gap)}초")
    fwd.root(f"rm -f /etc/cron.d/{mark}-*")
    return 0 if good else 1


if __name__ == "__main__":
    actions = {"check": check, "outage": outage}
    if len(sys.argv) < 2 or sys.argv[1] not in actions:
        sys.exit(__doc__)
    sys.exit(actions[sys.argv[1]](*sys.argv[2:]))
