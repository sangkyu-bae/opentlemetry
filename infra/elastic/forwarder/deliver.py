"""알림을 윗단이 받는 방법과 형식에 맞춰 보낸다 (실험 018).

TARGET_URL        http(s)://host/path
                  kafka://broker1:9092,broker2:9092/topic
                  syslog+tls://host:6514 | syslog+tcp://host:514 | syslog+udp://host:514
TARGET_FORMAT     json (기본) | cef
TARGET_MAX_BYTES  한 건의 최대 길이. 받는 쪽 한도보다 작아야 한다 (기본값은 아래 LIMITS)
TARGET_AUTH       HTTP 의 Authorization 헤더
TARGET_CA, TARGET_CERT, TARGET_KEY   HTTPS 와 syslog TLS 의 인증서
KAFKA_CONF        Kafka 접속 설정. 예: security.protocol=SASL_SSL;sasl.mechanism=SCRAM-SHA-512;sasl.username=...;sasl.password=...;ssl.ca.location=...
SYSLOG_CONFIRM    false 면 상대가 연결을 닫기를 기다리지 않는다. 받는 쪽이 연결을 닫지 않는 제품일 때만 쓴다

deliver() 가 예외 없이 끝나면 받는 쪽이 받은 것이다. UDP 만은 이 약속을 지킬 수 없다.
"""
import json
import logging
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from urllib.parse import urlsplit

TIMEOUT_SEC = 5
UDP_REFUSED_SEC = 0.02  # 받는 서버는 살아 있고 프로그램만 죽었으면 이 안에 거절(ICMP)이 온다
# rsyslog 의 기본 한도가 8KB 다. UDP 는 1500바이트가 넘으면 조각나고, 조각 하나만 잃어도 전부 사라진다. Kafka 의 기본 한도는 1MB
LIMITS = {"syslog+udp": 1400, "syslog+tcp": 8000, "syslog+tls": 8000}
SYSLOG_LEVEL = {"critical": 2, "high": 3, "medium": 4, "low": 5}
LOCAL0 = 16
KEEP = {"type", "id", "alert_id", "rule_id", "action", "block_ip", "time", "event_time"}  # 받는 쪽이 처리하는 데 쓰는 값은 자르지 않는다
QUIET = logging.Logger("kafka", logging.CRITICAL)  # 같은 오류를 1초에 몇 번씩 찍는다. 이유는 예외에 담는다
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


class Rejected(ValueError):
    """다시 보내도 같은 답이 온다. 이 알림만 건너뛴다."""


# ── 형식 ──
def as_json(body: dict) -> str:
    return json.dumps(body, ensure_ascii=False)


def as_cef(body: dict) -> str:
    """ArcSight CEF. 값에는 공격자가 정한 글자가 들어 있다. 구분 문자를 막지 않으면 명령으로 act= 같은 필드를 덮어쓸 수 있다."""
    def head(v: object) -> str:
        return CONTROL.sub(" ", str(v)).replace("\\", "\\\\").replace("|", "\\|")

    def value(v: object) -> str:
        text = str(v).replace("\\", "\\\\").replace("=", "\\=").replace("\r", "\\r").replace("\n", "\\n")
        return CONTROL.sub(" ", text)

    def millis(v: str | None) -> int | None:
        return v and int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)

    web = body.get("web") or {}
    app = web.get("app") or {}
    if body["type"] == "heartbeat":
        name, level = "heartbeat", 0 if body["healthy"] else 8
        detail = as_json({k: v for k, v in body.items() if k not in ("type", "id", "time")})
    else:
        name, level, detail = body["rule"], round((body.get("risk_score") or 50) / 10), None
    labels = {"command": body.get("command"), "blockIp": body.get("block_ip"), "webIps": ",".join(web.get("ips", [])), "webConfirmed": web and str(web["confirmed"]).lower(),
              "container": app.get("pod") or app.get("container"), "alertId": body.get("alert_id")}
    fields = {
        "cat": body["type"], "externalId": body["id"], "rt": millis(body.get("time")), "start": millis(body.get("event_time")), "act": body.get("action"),
        "outcome": None if body["type"] != "heartbeat" else "healthy" if body["healthy"] else "unhealthy",
        "dhost": body.get("host"), "duser": body.get("user"), "src": body.get("source_ip"), "dst": body.get("destination_ip"), "dpt": body.get("destination_port"),
        "dproc": body.get("process"), "sproc": body.get("parent"), "filePath": body.get("file"), "msg": body.get("reason") or detail,
        **{k: v for n, (label, text) in enumerate(labels.items(), 1) if text for k, v in ((f"cs{n}Label", label), (f"cs{n}", text))},
        **({"flexString1Label": "truncated", "flexString1": ",".join(body["truncated"])} if "truncated" in body else {}),
    }
    return "|".join(["CEF:0", "otel-lab", "elastic-forwarder", "1", head(body.get("rule_id") or body["type"]), head(name), str(level)]) + "|" + " ".join(
        f"{k}={value(v)}" for k, v in fields.items() if v not in (None, "", {}))


def fit(body: dict, limit: int) -> str:
    """한도를 넘으면 긴 값부터 줄이고 무엇을 줄였는지 적는다. 받는 쪽이 뒤를 자르면 JSON 이 깨져서 알림 전체를 읽지 못한다.

    공격자는 명령을 얼마든지 길게 쓸 수 있다. 앞에 의미 없는 글자를 채울 수도 있어서 앞과 뒤를 남긴다. 원본은 id 로 Elasticsearch 에서 찾는다."""
    text = encode(body)
    if len(text.encode("utf-8", "replace")) <= limit:
        return text
    small = json.loads(json.dumps(body))
    cut: set[str] = set()
    small["truncated"] = []

    def size() -> int:
        small["truncated"] = sorted(cut)
        return len(encode(small).encode("utf-8", "replace"))

    def texts(node: dict, path: str = "") -> list[tuple[int, dict, str, str]]:
        found = []
        for k, v in node.items():
            if isinstance(v, str) and k not in KEEP:
                found.append((len(v.encode("utf-8", "replace")), node, k, path + k))
            elif isinstance(v, dict):
                found += texts(v, f"{path}{k}.")
            elif isinstance(v, list):
                found += [x for item in v if isinstance(item, dict) for x in texts(item, f"{path}{k}.")]
        return found

    def shorten(shortest: int) -> None:
        while size() > limit:
            length, node, key, path = max(texts(small), key=lambda x: x[0], default=(0, {}, "", ""))
            if length < shortest:
                return
            part = len(node[key]) // 3
            node[key] = f"{node[key][:part]}…{node[key][-part:]}"
            cut.add(path)

    shorten(400)  # 요청이나 IP 를 버리기 전에 지나치게 긴 글자부터 줄인다
    web = small.get("web") or {}
    for key, n in (("requests", 1), ("ips", 10), ("requests", 0)):
        if size() > limit and len(web.get(key, [])) > n:
            web[key] = web[key][:n]
            cut.add(f"web.{key}")
    shorten(40)
    if size() > limit:
        raise Rejected(f"{limit}바이트에 맞출 수 없음")
    return encode(small)


# ── 방법 ──
def tls() -> ssl.SSLContext:
    """접속할 때마다 파일을 다시 읽는다. 한 번만 읽으면 새 인증서로 바꿔도 다시 띄울 때까지 만료된 것을 쓴다."""
    context = ssl.create_default_context(cafile=os.environ.get("TARGET_CA") or None)
    if cert := os.environ.get("TARGET_CERT"):
        context.load_cert_chain(cert, os.environ.get("TARGET_KEY") or None)
    return context


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """인증이 풀리면 로그인 화면으로 넘기는 서버가 있다. 따라가면 POST 가 GET 으로 바뀌어 알림은 사라지고, 토큰은 그 서버로 넘어간다."""

    def redirect_request(self, *args: object) -> None:
        return None


def http(body: dict, text: str) -> None:
    headers = {"Content-Type": "application/json" if encode is as_json else "text/plain; charset=utf-8", "Idempotency-Key": body["id"]}
    if auth := os.environ.get("TARGET_AUTH"):
        headers["Authorization"] = auth
    opener = urllib.request.build_opener(NoRedirect, *([urllib.request.HTTPSHandler(context=tls())] if url.scheme == "https" else []))
    try:
        opener.open(urllib.request.Request(TARGET, text.encode("utf-8", "replace"), headers), timeout=TIMEOUT_SEC).close()
    except urllib.error.HTTPError as e:
        text = " ".join(re.sub("<[^>]*>", " ", e.read()[:1000].decode(errors="replace")).split())[:200]
        why = " ".join(x for x in (str(e.code), (e.headers.get("Location") or "").partition("?")[0], text) if x)  # ? 뒤에는 세션 번호 같은 것이 들어 있다
        # 이 알림의 내용이 문제일 때만 건너뛴다. 인증 만료(401)나 주소 오류(404)로 버리면 고칠 때까지의 알림이 모두 사라진다
        raise (Rejected if e.code in (400, 413, 415, 422) else OSError)(why) from e


def kafka_sender() -> Callable[[dict, str], None]:
    from confluent_kafka import KafkaError, KafkaException, Producer  # Kafka 로 보낼 때만 필요하다

    trouble = ""  # 접속하지 못하면 결과에는 "시간 초과"만 남는다. 진짜 이유는 따로 온다
    producer = None

    def on_error(e: KafkaError) -> None:
        nonlocal trouble
        if e.code() != KafkaError._ALL_BROKERS_DOWN:  # 이유 뒤에 늘 따라온다
            trouble = e.str()

    extra = dict(x.split("=", 1) for x in os.environ.get("KAFKA_CONF", "").split(";") if x)
    topic = url.path.strip("/")
    # idempotence 는 acks=all 을 포함한다. 모든 복제본이 받아야 받은 것으로 친다
    conf = {"bootstrap.servers": url.netloc, "enable.idempotence": True, "message.timeout.ms": TIMEOUT_SEC * 1000, "linger.ms": 0, "error_cb": on_error, **extra}

    def send(body: dict, text: str) -> None:
        nonlocal producer, trouble
        done: list = []
        try:
            mine = producer = producer or Producer(conf, logger=QUIET)
            # 나중에 찾은 IP(type: web)가 원래 알림보다 먼저 읽히지 않게 같은 키를 쓴다
            mine.produce(topic, text.encode("utf-8", "replace"), key=body.get("alert_id") or body["id"], headers={"id": body["id"], "type": body["type"]},
                         on_delivery=lambda err, _: done.append(err))
            stop = time.time() + TIMEOUT_SEC * 2
            while not done and time.time() < stop:
                mine.poll(0.1)
        except KafkaException as e:
            done.append(e.args[0])
        if done and done[0] is None:
            trouble = ""
            return
        if done and done[0].code() == KafkaError.MSG_SIZE_TOO_LARGE:
            raise Rejected(str(done[0]))
        producer = None  # 다음에는 새로 접속한다. 인증서 파일은 처음 접속할 때만 읽고, 복구할 수 없는 오류가 난 것은 다시 쓸 수 없다
        raise OSError(f"{done[0].str() if done else '응답 없음'} {trouble}".strip())

    return send


def frame(body: dict, text: str) -> bytes:
    level = (6 if body["healthy"] else 2) if body["type"] == "heartbeat" else SYSLOG_LEVEL.get(body.get("severity") or "", 4)
    return f"<{LOCAL0 * 8 + level}>1 {datetime.now(timezone.utc).isoformat()} {socket.gethostname()} elastic-forwarder - {body['type']} - {text}".encode("utf-8", "replace")


def syslog_tcp(body: dict, text: str) -> None:
    """syslog 에는 받았다는 응답이 없다. 다 보냈다고 알리고, 상대가 끝까지 읽은 뒤 연결을 닫기를 기다린다."""
    data = frame(body, text)
    s = socket.create_connection((url.hostname, url.port), timeout=TIMEOUT_SEC)
    try:
        if url.scheme == "syslog+tls":
            s = tls().wrap_socket(s, server_hostname=url.hostname)
        s.sendall(f"{len(data)} ".encode() + data)  # 길이를 먼저 적는다. 줄바꿈으로 나누면 명령에 든 줄바꿈이 새 메시지가 된다
        if os.environ.get("SYSLOG_CONFIRM") == "false":
            return
        if isinstance(s, ssl.SSLSocket):
            try:
                s.unwrap()
            except ssl.SSLEOFError:
                pass  # rsyslog 는 TLS 의 마침 인사 없이 연결만 닫는다
        s.shutdown(socket.SHUT_WR)
        while s.recv(1024):
            pass
        # 인증서를 거절할 때도 똑같이 닫는다. 읽지 않고 닫았으면 보낸 것이 확인(ACK)되지 않고 거부(RST)된다
        stop = time.time() + TIMEOUT_SEC
        while unacked(s) and not s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) and time.time() < stop:
            time.sleep(0.002)
        if unacked(s):
            raise ConnectionError("받는 쪽이 읽지 않고 연결을 닫음 (인증서나 허용 목록 확인)")
    finally:
        s.close()


def unacked(s: socket.socket) -> int:
    import fcntl  # 리눅스에만 있다
    import termios

    return int.from_bytes(fcntl.ioctl(s.fileno(), termios.TIOCOUTQ, b"\0" * 4), "little")


def syslog_udp(body: dict, text: str) -> None:
    family, kind, proto, _, address = socket.getaddrinfo(url.hostname, url.port, type=socket.SOCK_DGRAM)[0]
    with socket.socket(family, kind, proto) as s:
        s.connect(address)
        s.settimeout(UDP_REFUSED_SEC)
        s.send(frame(body, text))
        try:
            s.recv(1)
        except TimeoutError:
            pass  # 답이 없는 것이 정상이다. 받았는지는 알 수 없다


def deliver(body: dict) -> None:
    transport(body, fit(body, LIMIT))


TARGET = os.environ["TARGET_URL"]
url = urlsplit(TARGET)
encode = {"json": as_json, "cef": as_cef}[os.environ.get("TARGET_FORMAT", "json")]
LIMIT = int(os.environ.get("TARGET_MAX_BYTES") or LIMITS.get(url.scheme, 900_000) - 200 * url.scheme.startswith("syslog"))  # syslog 머리말만큼 뺀다
transport = {"http": lambda: http, "https": lambda: http, "kafka": kafka_sender, "syslog+tcp": lambda: syslog_tcp, "syslog+tls": lambda: syslog_tcp, "syslog+udp": lambda: syslog_udp}[url.scheme]()
