"""실험 008: 같은 VM 에 Elastic Security 를 붙여서 Loki + Grafana(실험 011)와 비교하는 스크립트 (stdlib only).

사전 조건: docker compose -f infra/docker-compose.yml up -d, python -I scripts/ebpf_lab.py vm-up

사용법
  python -I scripts/elastic_lab.py up      # Elasticsearch, Kibana 기동 → VM 에 Elastic Agent 설치 → 탐지 규칙 켜기 (처음에 약 10분, 다운로드 약 1.7GB)
  python -I scripts/elastic_lab.py check   # 같은 공격을 하고 양쪽에 알림이 왔는지 비교 (약 2분)
  python -I scripts/elastic_lab.py down    # Elastic 컨테이너와 데이터 삭제 (VM 의 Agent 는 vm-down 때 같이 지워진다)

Kibana: http://localhost:5601 (사용자 elastic, 비밀번호는 infra/elastic/.env 의 ELASTIC_PASSWORD)
"""
from __future__ import annotations

import base64
import json
import random
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I 로 실행하면 같은 폴더를 찾지 못한다
from ebpf_lab import ALERT_NET, ROOT, SSH, VM_COMPOSE, loki, loki_lines, run, ssh  # noqa: E402

COMPOSE = ["docker", "compose", "-f", str(ROOT / "infra/elastic/docker-compose.yml")]
ENV_FILE = ROOT / "infra/elastic/.env"
ES, KIBANA = "http://localhost:9200", "http://localhost:5601"
VERSION = "9.5.9"
AGENT_SHA512 = "96e4731c5d88dfdb0e814bf5a25c67ee3ebc491fe6021e69a2b6e6e9f52c6e856f3c63c6f1ffc92a568b717466bf0af0168c22e43826ca87cb44dc9f3f66c0c4"
POLICY = "ebpf-lab-vm"

# 비교에 쓰는 기본 제공 규칙 (rule_id)
PREBUILT = {
    "8cb84371-d053-4f4f-bce0-c74990e28f28": "SSH 대입 성공 (15초에 25번 실패한 뒤 성공)",
    "1c27fa22-7727-4dd3-81c0-de6da5555feb": "SSH 대입 시도, 내부 IP (30초에 60번 실패)",
    "2215b8bd-1759-4ffa-8ab8-55c8e6b32e7f": "authorized_keys 변경",
    "17b0a495-4d9f-414c-8ad0-92f018b8e001": "systemd 서비스 생성",
    "46b082d7-ac87-44e0-87b7-f06b86176e6d": "SSH 설정 파일 변경",
    "5c495612-9992-49a7-afe3-0f647671fb60": "처음 보는 IP 의 SSH 접속",
}
# 실험 011 과 같은 조건. 순서를 볼 수 있다는 점만 다르다
CUSTOM = {
    "rule_id": "lab-ssh-fail-then-success", "name": "[실험 008] 3번 실패한 뒤 SSH 접속 성공", "description": "실험 011 규칙을 EQL 로 옮긴 것",
    "type": "eql", "language": "eql", "index": ["logs-system.auth-*"], "severity": "high", "risk_score": 73,
    "interval": "1m", "from": "now-12m", "enabled": True,
    "query": 'sequence by source.ip with maxspan=10m\n'
             '  [authentication where event.action == "ssh_login" and event.outcome == "failure"] with runs=3\n'
             '  [authentication where event.action == "ssh_login" and event.outcome == "success"]',
}


def settings() -> dict[str, str]:
    if not ENV_FILE.exists():
        keys = ("ELASTIC_PASSWORD", "KIBANA_PASSWORD", "KIBANA_ENCRYPTION_KEY")
        ENV_FILE.write_text("".join(f"{k}={secrets.token_hex(16)}\n" for k in keys), encoding="utf-8")
    return dict(line.split("=", 1) for line in ENV_FILE.read_text(encoding="utf-8").split())


def api(method: str, url: str, body: object = None, *, version: str | None = None, ok: tuple[int, ...] = ()) -> dict:
    """Elasticsearch 와 Kibana 호출. ok 에 적은 HTTP 오류는 빈 결과로 돌려준다."""
    auth = base64.b64encode(f"elastic:{settings()['ELASTIC_PASSWORD']}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}", "Content-Type": "application/json", "kbn-xsrf": "lab", "x-elastic-internal-origin": "lab"}
    if version:
        headers["elastic-api-version"] = version
    data = None if body is None else json.dumps(body).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers, method=method), timeout=120) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        if e.code in ok:
            return {}
        raise SystemExit(f"실패: {method} {url} → {e.code} {e.read().decode(errors='replace')[:600]}")


def wait(what: str, seconds: int, ready) -> None:
    begin = time.time()
    while time.time() - begin < seconds:
        try:
            if ready():
                print(f"{what} 준비 완료 ({time.time() - begin:.0f}초)", flush=True)
                return
        except (OSError, SystemExit):
            pass
        time.sleep(2)
    raise SystemExit(f"{what} 이(가) {seconds}초 안에 준비되지 않았습니다.")


def agent_online() -> bool:
    items = api("GET", f"{KIBANA}/api/fleet/agents?kuery=policy_id:{POLICY}")["items"]
    return any(x["status"] == "online" for x in items)


def install_agent() -> None:
    token = api("POST", f"{KIBANA}/api/fleet/service_tokens", {})["value"]
    # 명령어 인자는 Tetragon 이 그대로 기록해서 Loki 에 남긴다. 토큰은 표준 입력으로 보내 파일로 넘긴다
    run([*VM_COMPOSE, "exec", "-T", "vm", *SSH, "-l", "appuser", "127.0.0.1",
         "sudo install -d -m 700 /etc/elastic-lab && sudo sh -c 'umask 077; cat > /etc/elastic-lab/token'"], stdin=token)
    # Tetragon 의 상태 확인 포트와 Agent 의 내부 포트가 둘 다 6789 다. 겹치면 Agent 가 뜨지 못하고 설치가 끝나지 않는다
    ssh("echo -n localhost:6790 | sudo tee /etc/tetragon/tetragon.conf.d/health-server-address && sudo systemctl restart tetragon")
    name = f"elastic-agent-{VERSION}-linux-x86_64"
    tar = f"{name}.tar.gz"  # 압축을 끝까지 풀어야 지운다. 남아 있으면 중간에 멈춘 것이다
    ssh(f"cd /tmp && {{ test -d {name} && test ! -f {tar} || {{ curl -fsSLO https://artifacts.elastic.co/downloads/beats/elastic-agent/{tar}"
        f" && echo '{AGENT_SHA512}  {tar}' | sha512sum -c - && tar -xzf {tar} && rm {tar}; }}; }}")
    # VM 한 대뿐이라 Fleet Server 를 같은 Agent 가 겸한다. 운영에서는 따로 둔다
    ssh(f"cd /tmp/{name} && sudo ./elastic-agent install --non-interactive --install-servers --fleet-server-es=http://elasticsearch:9200"
        f" --fleet-server-service-token-path=/etc/elastic-lab/token --fleet-server-policy={POLICY} --fleet-server-insecure-http --insecure")
    ssh(f"rm -rf /tmp/{name}")


def up() -> None:
    env = settings()
    run([*COMPOSE, "up", "-d", "elasticsearch"])
    wait("Elasticsearch", 120, lambda: api("GET", f"{ES}/_cluster/health")["status"] in ("yellow", "green"))
    api("POST", f"{ES}/_security/user/kibana_system/_password", {"password": env["KIBANA_PASSWORD"]})
    run([*COMPOSE, "up", "-d", "kibana"])
    wait("Kibana", 240, lambda: api("GET", f"{KIBANA}/api/status")["status"]["overall"]["level"] == "available")
    print("라이선스:", api("GET", f"{ES}/_license")["license"]["type"])

    api("POST", f"{KIBANA}/api/fleet/setup", {})
    if not api("GET", f"{KIBANA}/api/fleet/agent_policies/{POLICY}", ok=(404,)):
        api("POST", f"{KIBANA}/api/fleet/agent_policies?sys_monitoring=true",
            {"id": POLICY, "name": POLICY, "namespace": "default", "has_fleet_server": True, "monitoring_enabled": []})
        endpoint = api("GET", f"{KIBANA}/api/fleet/epm/packages/endpoint")["item"]["version"]
        # DataCollection: 기록만 하고 막지 않는다. 막으면 Tetragon 쪽 결과도 달라진다
        api("POST", f"{KIBANA}/api/fleet/package_policies", {
            "name": "defend", "namespace": "default", "policy_id": POLICY, "enabled": True,
            "inputs": [{"enabled": True, "streams": [], "type": "ENDPOINT_INTEGRATION_CONFIG",
                        "config": {"_config": {"value": {"type": "endpoint", "endpointConfig": {"preset": "DataCollection"}}}}}],
            "package": {"name": "endpoint", "title": "Elastic Defend", "version": endpoint}})
        print("Agent 정책 생성: Fleet Server, System, Elastic Defend", endpoint, flush=True)

    # VM 은 docker 의 컨테이너 이름을 찾지 못해서 주소를 직접 넣는다
    es_ip = run(["docker", "inspect", "-f", '{{(index .NetworkSettings.Networks "otel-lab_default").IPAddress}}', run([*COMPOSE, "ps", "-q", "elasticsearch"])])
    ssh(f"sudo sed -i '/ elasticsearch$/d' /etc/hosts; echo '{es_ip} elasticsearch' | sudo tee -a /etc/hosts")
    if ssh("sudo test -x /opt/Elastic/Agent/elastic-agent && echo yes", check=False) != "yes":
        install_agent()
    wait("Elastic Agent", 120, agent_online)
    rules()


def install_rules(wanted: dict[str, str]) -> int:
    """기본 제공 룰을 설치한다(켜지는 않는다). 아직 설치하지 않은 룰의 수를 돌려준다."""
    # 설치 목록은 내부 API 라 Kibana 버전을 올리면 바뀔 수 있다 (9.5.9 에서 확인)
    base = f"{KIBANA}/internal/detection_engine/prebuilt_rules/installation"
    found, page = {}, 1
    while True:
        got = api("POST", f"{base}/_review", {"page": page, "per_page": 500, "fields": ["rule_id", "version"]}, version="1")["rules"]
        found.update({x["rule_id"]: x["version"] for x in got})
        page += 1
        if len(got) < 500:
            break
    todo = [{"rule_id": k, "version": found[k]} for k in wanted if k in found]
    if todo:
        api("POST", f"{base}/_perform", {"mode": "SPECIFIC_RULES", "rules": todo}, version="1")
    return len(found) - len(todo)


def rules() -> None:
    api("POST", f"{KIBANA}/api/detection_engine/index", {})
    package = f"{KIBANA}/api/fleet/epm/packages/security_detection_engine"  # 기본 제공 규칙 묶음
    if api("GET", package)["item"]["status"] != "installed":
        api("POST", package, {})
    left = install_rules(PREBUILT)
    for rule_id in PREBUILT:
        api("PATCH", f"{KIBANA}/api/detection_engine/rules", {"rule_id": rule_id, "enabled": True}, version="2023-10-31")
    if not api("GET", f"{KIBANA}/api/detection_engine/rules?rule_id={CUSTOM['rule_id']}", version="2023-10-31", ok=(404,)):
        api("POST", f"{KIBANA}/api/detection_engine/rules", CUSTOM, version="2023-10-31")
    print(f"아직 설치하지 않은 기본 규칙 {left}개")
    print(f"탐지 규칙: 기본 제공 {len(PREBUILT)}개, 직접 만든 것 1개 켜짐")


def search(index: str, filters: list, size: int = 1000) -> list[dict]:
    body = {"size": size, "query": {"bool": {"filter": filters}}, "sort": [{"@timestamp": "asc"}]}
    hits = api("POST", f"{ES}/{index}/_search?ignore_unavailable=true&allow_no_indices=true", body)["hits"]["hits"]
    return [x["_source"] for x in hits]


def field(doc: dict, path: str) -> object:
    """점이 든 이름과 중첩된 이름이 섞여 있어서 둘 다 찾는다."""
    if path in doc:
        return doc[path]
    parts = path.split(".")
    for i in range(1, len(parts)):
        head = doc.get(".".join(parts[:i]))
        if isinstance(head, dict):
            found = field(head, ".".join(parts[i:]))
            if found is not None:
                return found
    return None


def alerts_since(since: str) -> list[dict]:
    """EQL sequence 는 재료가 된 이벤트마다 보조 알림(building block)도 만든다. 화면에 보이는 알림만 센다."""
    docs = search(".alerts-security.alerts-default", [{"range": {"@timestamp": {"gte": since}}}])
    return [x for x in docs if not field(x, "kibana.alert.building_block_type")]


def together(jobs: list[tuple]) -> None:
    """동시에 실행한다. 스레드 안의 오류는 그냥 두면 조용히 사라지므로 모아서 다시 던진다."""
    errors: list[BaseException] = []

    def safe(work, *args) -> None:
        try:
            work(*args)
        except BaseException as e:  # noqa: BLE001  (run 은 SystemExit 을 던진다)
            errors.append(e)

    threads = [threading.Thread(target=safe, args=job) for job in jobs]
    [t.start() for t in threads]
    [t.join() for t in threads]
    if errors:
        raise errors[0]


def rerun_rules() -> None:
    """기본 규칙은 5분마다 돈다. 껐다 켜면 바로 한 번 실행된다."""
    def toggle(rule_id: str) -> None:
        for enabled in (False, True):
            api("PATCH", f"{KIBANA}/api/detection_engine/rules", {"rule_id": rule_id, "enabled": enabled}, version="2023-10-31")

    together([(toggle, x) for x in (*PREBUILT, CUSTOM["rule_id"])])


PASSWORD_ON = "/etc/ssh/sshd_config.d/00-lab-password.conf"


def check() -> int:
    mark = f"lab{uuid.uuid4().hex[:6]}"
    since = datetime.now(timezone.utc).isoformat()
    start = time.time_ns() - 10**9
    vm = run([*VM_COMPOSE, "ps", "-q", "vm"])
    run(["docker", "network", "create", "--internal", "--subnet", "10.213.0.0/16", ALERT_NET], check=False)
    run(["docker", "network", "connect", "--alias", "alert-vm", ALERT_NET, vm], check=False)

    # PC 가 절전했다 깨면 VM 시계만 늦는다. 규칙은 최근 몇 분만 보므로 시계가 틀리면 아무것도 찾지 못한다
    ssh(f"sudo date -u -s @{time.time():.0f}")

    base = " ".join(SSH) + " -o BatchMode=yes"               # 키가 거부되면 비밀번호를 묻지 않고 끝낸다
    login = f"{base} appuser@alert-vm true"
    unknown = f"{base} nobody-{mark}@alert-vm true"          # 없는 계정: 양쪽 다 실패로 읽는다
    rejected = f"{base} root@alert-vm true"                  # 있는 계정인데 키가 거부됨

    def guess(times: int) -> str:  # 한 번 접속해서 비밀번호를 times 번 틀린다. VM 계정에는 비밀번호가 없어서 성공할 수 없다
        return (f"{' '.join(SSH)} -o PubkeyAuthentication=no -o PreferredAuthentications=password -o NumberOfPasswordPrompts={times}"
                " appuser@alert-vm true")

    def many(connections: int, times: int) -> str:
        return " & ".join([guess(times)] * connections) + " & wait"

    plans = {
        "B1": [unknown] * 3 + [login],
        "B1k": [rejected] * 3 + [login],
        "B2": [login] + [unknown] * 3,
        # 기본 규칙은 25번 실패와 성공이 15초 안에 있어야 한다. 넉넉히 들어가도록 접속을 여러 개 동시에 연다
        "B3": [many(10, 3), login],      # 30번 틀리고 성공. 접속마다 3번 틀리고 스스로 끊는다
        "B3m": [many(10, 6), login],     # 60번 틀리고 성공. 접속마다 6번을 채워서 sshd 가 끊는다 (MaxAuthTries)
        "B4": [many(12, 6)],            # 72번 틀리기만 한다
    }
    ips = {k: f"10.213.{random.randint(1, 254)}.{random.randint(2, 254)}" for k in plans}

    def client(name: str) -> None:
        run(["docker", "run", "--rm", "--init", "--network", ALERT_NET, "--ip", ips[name], "-v", "otel-lab-ebpf-vm_keys:/keys:ro",
             "-e", "SSH_ASKPASS=/bin/echo", "-e", "SSH_ASKPASS_REQUIRE=force",
             "--entrypoint", "bash", "otel-lab/ebpf-vm", "-c", "; ".join(plans[name])], check=False)

    try:
        # B7: sshd 설정 변경이면서, 비밀번호 공격을 하기 위한 준비다. 끝나면 되돌린다
        # MaxStartups: 기본값이면 동시에 10개를 넘는 접속을 sshd 가 일부 끊어서 횟수가 흔들린다
        ssh(f"printf 'PasswordAuthentication yes\\nMaxStartups 100\\n' | sudo tee {PASSWORD_ON} && sudo systemctl reload ssh")
        together([(client, k) for k in plans])
        # B5: 계정 2개에 키를 심는다. 이 규칙은 "이 서버에서 5일 안에 처음 이 파일을 바꾼 프로그램"만 알리므로
        # 실행마다 새 이름의 셸을 쓴다. 같은 프로그램이 2개를 바꾸므로 알림은 1건만 온다
        ssh(f"sudo cp /usr/bin/bash /usr/local/bin/{mark}-sh; for u in {mark} {mark}b; do sudo useradd -m $u; sudo install -d -o $u /home/$u/.ssh; done")
        # 명령을 표준 입력으로 넣는다. 셸 안에서 echo 로 쓰면 새 프로세스가 생기지 않아 명령 기록에도 남지 않는다
        # Windows 에서는 줄바꿈이 CRLF 로 바뀌므로 한 줄로 보낸다
        run([*VM_COMPOSE, "exec", "-T", "vm", *SSH, "-l", "appuser", "127.0.0.1", f"sudo /usr/local/bin/{mark}-sh"], stdin=(
            f"for u in {mark} {mark}b; do echo ssh-ed25519 AAAA-lab >> /home/$u/.ssh/authorized_keys; sleep 1; done; "
            f"printf '[Service]\\nExecStart=/bin/true\\n' > /etc/systemd/system/{mark}.service"))  # B6
        ended = time.time()
    finally:
        ssh(f"sudo rm -f {PASSWORD_ON} /etc/systemd/system/{mark}.service /usr/local/bin/{mark}-sh; sudo systemctl reload ssh;"
            f" sudo userdel -r {mark}; sudo userdel -r {mark}b", check=False)
        run(["docker", "network", "disconnect", ALERT_NET, vm], check=False)
        run(["docker", "network", "rm", ALERT_NET], check=False)

    recent = {"range": {"@timestamp": {"gte": since}}}

    def arrived() -> bool:
        files = search("logs-endpoint.events.file-*", [recent, {"wildcard": {"file.path": f"*{mark}*"}}])
        last = search("logs-system.auth-*", [recent, {"term": {"source.ip": ips["B4"]}}])
        return bool(last) and any(field(x, "file.path").endswith(".service") for x in files)

    wait("로그 도착", 60, arrived)
    time.sleep(5)
    rerun_rules()

    def mine() -> dict[str, Counter]:
        got: dict[str, Counter] = {k: Counter() for k in (*plans, "B5", "B6", "B7")}
        for x in alerts_since(since):
            rule, path, ip = field(x, "kibana.alert.rule.rule_id"), str(field(x, "file.path")), field(x, "source.ip")
            for k, v in ips.items():
                got[k][rule] += ip == v
            got["B5"][rule] += path in (f"/home/{mark}/.ssh/authorized_keys", f"/home/{mark}b/.ssh/authorized_keys")
            got["B6"][rule] += path.endswith(f"/{mark}.service")
            got["B7"][rule] += path == PASSWORD_ON
        return {k: +v for k, v in got.items()}

    success, attempt, keys, unit, config, new_ip = PREBUILT
    begin = time.time()
    while time.time() - begin < 60:
        got = mine()
        if got["B5"][keys] and got["B6"][unit] and got["B7"][config] and got["B1"][CUSTOM["rule_id"]]:
            break
        time.sleep(3)
    time.sleep(8)
    got = mine()

    grafana = Counter(x[1].get("client_address") for x in loki_lines('{service_name="alert"} | app_alert_status="firing"', start))
    ours = Counter((x[1].get("client_address"), x[1]["app_login_event"]) for x in
                   loki_lines('{service_name="os-login"} | app_login_event=~"accepted|failed"', start))
    theirs = Counter((field(x, "source.ip"), field(x, "event.outcome")) for x in search(
        "logs-system.auth-*", [recent, {"term": {"event.action": "ssh_login"}}], 5000))
    writes = [x for x in loki('{service_name="tetragon"} | host_name="target-vm" | file_path != ""', start)]

    # (Grafana 알림, Elastic 대입 공격 규칙, 직접 만든 규칙). 처음 실행해서 확인한 결과이고, 달라지면 실패로 본다
    expect = {"B1": (True, None, True), "B1k": (True, None, False), "B2": (True, None, False), "B3": (True, success, True),
              "B3m": (False, success, True), "B4": (False, attempt, False)}

    def cell(yes: object) -> str:
        return "알림" if yes else "-"

    good = True
    print(f"marker={mark}, IP={ips}")
    print("| # | 실패로 읽은 횟수 (Loki / Elastic) | Grafana | Elastic 기본 규칙 | Elastic 직접 만든 규칙 | 전과 같음 |\n|---|---|---|---|---|---|")
    for k, ip in ips.items():
        fired = [r for r in (success, attempt) if got[k][r]]
        want, rule, own = expect[k]
        ok = bool(grafana[ip]) == want and (rule in fired if rule else not fired) and bool(got[k][CUSTOM["rule_id"]]) == own
        good &= ok
        names = ", ".join(f"{PREBUILT[r]} {got[k][r]}건" for r in fired)
        print(f"| {k} | {ours[(ip, 'failed')]} / {theirs[(ip, 'failure')]} | {cell(grafana[ip])} | {names or '-'} | {cell(got[k][CUSTOM['rule_id']])} | {'✅' if ok else '❌'} |")
    for k, rule, path, want in (("B5", keys, "/.ssh/authorized_keys", 1), ("B6", unit, f"/{mark}.service", 1), ("B7", config, PASSWORD_ON, 1)):
        ok = got[k][rule] == want
        good &= ok
        seen = sum(x[1]["file_path"].endswith(path) for x in writes)
        print(f"| {k} | Loki 에 파일 기록 {seen}건 | - | {PREBUILT[rule]} {got[k][rule]}건 | | {'✅' if ok else '❌'} |")
    print(f"처음 보는 IP 규칙: {sum(v[new_ip] for v in got.values())}건 / 접속에 성공한 새 IP {sum(ours[(ip, 'accepted')] > 0 for ip in ips.values())}개."
          f" 공격이 끝나고 판정까지 {time.time() - ended:.0f}초")
    return 0 if good else 1


def down() -> None:
    settings()
    run([*COMPOSE, "--profile", "forward", "down", "-v"])  # 실험 012 의 전달 프로그램도 같이 내린다
    print("Elastic 컨테이너와 데이터를 삭제했습니다.")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    actions = {"up": up, "rules": rules, "check": check, "down": down}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        raise SystemExit(__doc__)
    sys.exit(actions[sys.argv[1]]())
