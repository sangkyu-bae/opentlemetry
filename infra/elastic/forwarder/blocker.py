"""차단 서버. 차단 요청을 받아 목록을 만들고, 각 서버의 enforce.py 가 가져가게 한다 (stdlib only, 실험 020).

POST   /alerts           전달 프로그램이 보내는 알림 (send 토큰)
GET    /blocks           지금 막을 IP 와 남은 초 (read 토큰)
GET    /status           막은 이유, 보류한 것, 서버별 적용 상태 (admin 토큰)
PUT    /blocks/<ip>?sec= 사람이 막는다 (admin 토큰)
DELETE /blocks/<ip>      사람이 푼다. 그 뒤로 RELEASE_SEC 동안은 자동으로 막지 않는다 (admin 토큰)

토큰을 셋으로 나눈 이유: 감시 대상 서버는 뚫릴 수 있다. 거기 있는 read 토큰으로는 차단을 풀거나 남을 막지 못한다.
"""
import hmac
import ipaddress
import json
import os
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from neverblock import Net, never_block, protected

STORE = Path(os.environ.get("STORE", "/data/blocks.json"))
BLOCK_SEC = int(os.environ.get("BLOCK_SEC") or 3600)            # 여러 사람이 IP 하나를 같이 쓰기도 해서 오래 막지 않는다
RELEASE_SEC = int(os.environ.get("RELEASE_SEC") or 86400)
MAX_NEW, WINDOW_SEC = int(os.environ.get("MAX_NEW") or 30), 600  # 10분에 이보다 많이 막으려 하면 룰이 잘못된 것일 수 있어서 멈춘다
MAX_SEC = 30 * 86400
lock = threading.Lock()
state: dict = {"blocks": {}, "released": {}, "held": {}}
servers: dict[str, dict] = {}
list_error = ""


def log(*args: object) -> None:
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def target(text: str) -> str:
    """막는 단위. IPv6 는 한 사람이 /64 를 통째로 받아서 주소 하나만 막으면 바로 옆 주소로 온다."""
    ip = ipaddress.ip_address(text)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return str(ip) if ip.version == 4 else str(ipaddress.ip_network((ip, 64), strict=False))


def save() -> None:
    """파일에 남긴 뒤에 받았다고 답한다. 답한 뒤에 죽어도 차단이 사라지지 않는다."""
    tmp = STORE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(STORE)


def prune(now: float) -> None:
    for name in ("blocks", "released", "held"):
        state[name] = {k: v for k, v in state[name].items() if v["until"] > now}


def never() -> list[Net] | None:
    """막으면 안 되는 목록. 파일이 잘못됐으면 None 이고, 고칠 때까지 새로 막지 않는다. 이미 막은 것은 그대로 둔다."""
    global list_error
    try:
        nets, error = never_block(), ""
    except (OSError, ValueError, KeyError) as e:
        nets, error = None, repr(e)
    if error != list_error:
        log("막으면 안 되는 목록을 읽지 못함. 고칠 때까지 새로 막지 않음:" if error else "막으면 안 되는 목록을 다시 읽음", error)
        list_error = error
    return nets


def receive(alert: dict) -> str:
    """알림 하나를 처리하고 무엇을 했는지 돌려준다. 같은 알림이 또 와도 결과가 같다."""
    if alert.get("action") != "block" or not alert.get("block_ip"):
        return "막을 것 없음"
    key, now = target(alert["block_ip"]), time.time()
    # 받은 시각이 아니라 알림이 생긴 시각부터 센다. 밀렸다가 늦게 온 알림으로 이미 주인이 바뀐 IP 를 막지 않는다
    until = min(now, datetime.fromisoformat(alert["time"]).timestamp()) + BLOCK_SEC
    with lock:
        prune(now)
        old = state["blocks"].get(key)
        if until <= now:
            return "오래된 알림"
        if key in state["released"]:
            return "사람이 푼 IP"
        if (nets := never()) is None:
            return "막으면 안 되는 목록을 읽지 못해서 막지 않음"
        if protected(key, nets):
            return "막으면 안 되는 IP"
        entry = {"until": until, "since": now, "by": "auto", "why": alert.get("rule"), "host": alert.get("host"), "alert_id": alert.get("alert_id") or alert.get("id")}
        if old:
            if old["until"] >= until:
                return "이미 막음"
            entry |= {"since": old["since"], "by": old["by"]}
        elif sum(x["by"] == "auto" and x["since"] > now - WINDOW_SEC for x in state["blocks"].values()) >= MAX_NEW:
            state["held"][key] = entry
            save()
            return f"보류. {WINDOW_SEC // 60}분에 {MAX_NEW}개를 넘음"
        state["blocks"][key] = entry
        state["held"].pop(key, None)
        save()
        return "연장" if old else "막음"


def listing() -> dict[str, int]:
    """남은 초로 준다. 시각으로 주면 시계가 틀린 서버가 너무 일찍 풀거나 영영 풀지 않는다."""
    now, nets = time.time(), never() or []
    if wrong := [k for k in state["blocks"] if protected(k, nets)]:
        # 숨기기만 하면 나중에 목록 파일에 오타가 났을 때 다시 막힌다
        state["blocks"] = {k: v for k, v in state["blocks"].items() if k not in wrong}
        save()
        log("막으면 안 되는 목록에 있어서 풂", wrong)
    return {k: max(1, round(v["until"] - now)) for k, v in state["blocks"].items() if v["until"] > now}


class Handler(BaseHTTPRequestHandler):
    def reply(self, code: int, body: object = None) -> None:
        data = json.dumps(body or {}, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_one(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))  # 거절할 때도 읽어야 상대가 답을 받는다
        token = (self.headers.get("Authorization") or "").removeprefix("Bearer ").encode("utf-8", "replace")
        role = next((r for r, t in TOKENS.items() if hmac.compare_digest(t.encode(), token)), None)
        url = urlsplit(self.path)
        route = (self.command, "/" + url.path.split("/")[1])
        need = {("POST", "/alerts"): "send", ("GET", "/blocks"): "read", ("GET", "/status"): "admin", ("PUT", "/blocks"): "admin", ("DELETE", "/blocks"): "admin"}.get(route)
        if role is None or role != need:
            log("거절", self.client_address[0], self.command, url.path, role or "토큰 없음")
            return self.reply(401 if role is None else 403)
        try:
            if need == "send":
                alert = json.loads(body)
                if (done := receive(alert)) != "막을 것 없음":
                    log(done, alert["block_ip"], alert.get("rule"))
                return self.reply(200, {"result": done})
            if need == "read":
                with lock:
                    servers[self.headers.get("X-Host", "?")] = {"at": time.time(), "applied": self.headers.get("X-Applied")}
                    return self.reply(200, {"blocks": listing()})
            with lock:
                prune(time.time())
                if route[1] == "/status":
                    left = listing()
                    return self.reply(200, {**state, "listing": left, "servers": servers, "list_error": list_error})
                return self.by_hand(target(unquote(url.path.split("/", 2)[2])), parse_qs(url.query))
        except (ValueError, KeyError, TypeError, IndexError) as e:
            log("읽을 수 없는 요청", self.command, url.path, repr(e))
            self.reply(400, {"error": repr(e)})

    def by_hand(self, key: str, query: dict) -> None:
        now = time.time()
        state["held"].pop(key, None)
        if self.command == "DELETE":
            found = state["blocks"].pop(key, None) is not None
            state["released"][key] = {"until": now + RELEASE_SEC}
            save()
            log("사람이 풂", key)
            return self.reply(200, {"was_blocked": found})
        if (nets := never()) is None or protected(key, nets):
            return self.reply(409, {"error": "막으면 안 되는 IP" if nets else f"막으면 안 되는 목록을 읽지 못함: {list_error}"})
        sec = min(int(query.get("sec", [BLOCK_SEC])[0]), MAX_SEC)
        if sec <= 0:
            raise ValueError(sec)
        state["released"].pop(key, None)
        state["blocks"][key] = {"until": now + sec, "since": now, "by": "human", "why": None, "host": None, "alert_id": None}
        save()
        log("사람이 막음", key, sec, "초")
        self.reply(200, {"sec": sec})

    do_GET = do_POST = do_PUT = do_DELETE = handle_one

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    TOKENS = {r: os.environ[f"{r.upper()}_TOKEN"] for r in ("send", "read", "admin")}
    if min(map(len, TOKENS.values())) < 16 or len(set(TOKENS.values())) < 3:
        raise SystemExit("토큰 셋을 서로 다르게, 16자 이상으로 정해야 한다. python -I scripts/block_lab.py up 이 만들어 준다")
    if STORE.exists():
        state |= json.loads(STORE.read_text(encoding="utf-8"))
    log("시작. 막혀 있는 IP", len(listing()), "개")
    ThreadingHTTPServer(("0.0.0.0", 8097), Handler).serve_forever()
