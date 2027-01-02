"""차단 목록을 1초마다 가져와 이 서버의 방화벽(nftables)에 넣는다. root 로 돈다 (stdlib only, 실험 020).

- 푸는 시각은 커널이 지킨다. 이 프로그램이나 차단 서버가 죽어도 시간이 되면 풀린다.
- 컨테이너와 k8s 로 가는 요청도 막히도록, 목적지가 바뀌기 전인 prerouting 에서 막는다.
- 막을 때 이미 열려 있던 접속도 닫는다. 그냥 두면 차단이 풀린 뒤에 되살아난다.
- 마지막 목록을 저장해 둔다. 서버를 다시 켜면 네트워크가 열리기 전에 그것부터 넣는다 (enforce.py --restore).
"""
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

URL, TOKEN = os.environ["BLOCK_URL"], os.environ["READ_TOKEN"]
POLL_SEC, MAX_SEC = 1, 30 * 86400
VERIFY_SEC = 10  # 누가 방화벽을 초기화했는지 본다. 볼 때마다 프로세스가 하나 떠서 보안 기록에 남으므로 자주 하지 않는다
TABLE = "inet lab_block"
SAVED = Path("/var/lib/lab-block/last.json")
CONNTRACK = shutil.which("conntrack")  # k8s 노드에는 들어 있다
ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError)


def log(*args: object) -> None:
    print(*args, flush=True)


def fetch(applied: int) -> dict[str, float]:
    """막을 주소와 풀 시각. 서버의 시계가 바뀌어도 상관없도록 monotonic 으로 잰다."""
    request = urllib.request.Request(URL, headers={"Authorization": f"Bearer {TOKEN}", "X-Host": socket.gethostname(), "X-Applied": str(applied)})
    with urllib.request.urlopen(request, timeout=5) as r:
        blocks = json.load(r)["blocks"]
    now, want = time.monotonic(), {}
    for text, sec in blocks.items():
        net = ipaddress.ip_network(text)  # 글자를 그대로 방화벽 명령에 넣지 않는다
        # 차단 서버가 잘못돼도 내부망이나 넓은 대역은 막지 않는다
        if net.is_global and net.prefixlen >= (32 if net.version == 4 else 64):
            want[str(net.network_address) if net.version == 4 else str(net)] = now + min(int(sec), MAX_SEC)
        else:
            log("무시함", text)
    return want


def blocked_now() -> set[str] | None:
    """방화벽에 실제로 들어 있는 주소. 표나 규칙이 없어졌으면 None."""
    p = subprocess.run(["nft", "-j", "list", "table", *TABLE.split()], capture_output=True, text=True, timeout=10)
    if p.returncode:
        return None
    items = json.loads(p.stdout)["nftables"]
    if sum("rule" in x for x in items) != 4:
        return None
    found = set()
    for s in (x["set"] for x in items if "set" in x):
        for e in s.get("elem", []):
            v = e["elem"]["val"] if isinstance(e, dict) and "elem" in e else e
            found.add(f"{v['prefix']['addr']}/{v['prefix']['len']}" if isinstance(v, dict) else v)
    return found


def apply(want: dict[str, float]) -> None:
    """표를 통째로 바꾼다. nft 는 한 번에 바꾸므로 그 사이에 열리는 틈이 없다."""
    now = time.monotonic()

    def elements(v6: bool) -> str:
        rows = [f"{k} timeout {max(1, round(t - now))}s" for k, t in want.items() if (":" in k) == v6]
        return f"elements = {{ {', '.join(rows)} }}" if rows else ""

    script = f"""add table {TABLE}
delete table {TABLE}
table {TABLE} {{
  set v4 {{ type ipv4_addr; flags timeout; {elements(False)} }}
  set v6 {{ type ipv6_addr; flags interval, timeout; {elements(True)} }}
  chain from_ip {{ type filter hook prerouting priority -310; ip saddr @v4 counter drop; ip6 saddr @v6 counter drop; }}
  chain to_ip {{ type filter hook postrouting priority 0; ip daddr @v4 counter drop; ip6 daddr @v6 counter drop; }}
}}
"""
    subprocess.run(["nft", "-f", "-"], input=script, text=True, check=True, capture_output=True, timeout=10)
    SAVED.parent.mkdir(exist_ok=True)
    tmp = SAVED.with_suffix(".tmp")
    tmp.write_text(json.dumps({"at": time.time(), "left": {k: t - now for k, t in want.items()}}))
    tmp.replace(SAVED)


def saved() -> dict[str, float]:
    """다시 켜기 전의 목록. 시계가 틀려도 저장할 때 남아 있던 시간보다 오래 막지는 않는다."""
    try:
        old = json.loads(SAVED.read_text())
        gone = max(0, time.time() - old["at"])
        return {k: time.monotonic() + left - gone for k, left in old["left"].items() if left > gone}
    except FileNotFoundError:
        return {}
    except ERRORS as e:
        log("저장해 둔 목록을 읽지 못함:", repr(e))
        return {}


def close_open(addresses: set[str]) -> None:
    """이 서버와 그 안의 컨테이너(네트워크가 따로 있다)에 열려 있던 접속을 닫는다."""
    spaces = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            spaces.setdefault(os.readlink(f"/proc/{pid}/ns/net"), pid)
        except OSError:
            pass  # 그 사이에 끝난 프로세스
    peers = [f"dst [{a.partition('/')[0]}]/64" if ":" in a else f"dst {a}" for a in addresses]
    for pid in spaces.values():
        for k in range(0, len(peers), 50):
            subprocess.run(["nsenter", "-t", pid, "-n", "ss", "-K", " or ".join(peers[k:k + 50])], capture_output=True, timeout=10)
    # k8s NodePort 는 출발 IP 를 노드의 IP 로 바꿔서 위에서 찾지 못한다. 주소를 바꿔 주던 기록을 지우면 그 접속은 더 이어지지 못한다
    if CONNTRACK:
        for a in addresses:
            for side in ("-s", "-d"):
                subprocess.run([CONNTRACK, "-D", "-f", "ipv6" if ":" in a else "ipv4", side, a], capture_output=True, timeout=10)


def main() -> None:
    want = saved()
    applied: dict[str, float] = {}
    there: set[str] | None = None
    checked, trouble = float("-inf"), ""
    while True:
        try:
            now = time.monotonic()
            applied = {k: t for k, t in applied.items() if t > now}
            try:
                want, error = fetch(len(applied)), ""
            except ERRORS as e:
                want, error = {k: t for k, t in want.items() if t > now}, f"목록을 가져오지 못함. 막은 것은 그대로 둔다: {e!r}"
            changed = want.keys() != applied.keys() or any(abs(t - applied[k]) > 5 for k, t in want.items())
            if changed or now - checked > VERIFY_SEC:
                there, checked = blocked_now(), now
                changed |= there is None or bool(want.keys() - there)
            if changed:
                apply(want)
                new = want.keys() - (there or set())
                log("막은 IP", len(want), "개. 새로", sorted(new)[:10], "뺀", sorted((there or set()) - want.keys())[:10], "" if there is not None else "(표를 새로 만듦)")
                if new:
                    close_open(new)
                applied = dict(want)
        except ERRORS as e:
            error = f"방화벽에 넣지 못함: {e!r} {getattr(e, 'stderr', '') or ''}"
        if error != trouble:
            log(error or "다시 정상")
            trouble = error
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    if sys.argv[1:] == ["--restore"]:
        apply(saved())
    else:
        main()
