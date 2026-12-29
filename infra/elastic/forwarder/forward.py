"""Elastic Security 알림을 읽어서 윗단으로 보낸다 (stdlib only, 실험 012).

무료 라이선스에서는 Kibana 가 webhook 을 보내지 못해서 만들었다.
- 보낸 것이 확인된 알림만 "보냄"으로 적는다. 그래서 빠지지는 않지만, 응답을 못 받으면 같은 알림을 다시 보낸다.
  받는 쪽은 id(= Idempotency-Key 헤더)로 중복을 걸러야 한다.
- 어디까지 보냈는지는 Elasticsearch 에 적어 둔다. 다시 떠도 이어서 보낸다.
- 조용한 것과 고장 난 것을 구분하도록 10초마다 생존 신호를 보낸다.
"""
import http.client
import ipaddress
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

ES, KEY, TARGET = os.environ["ES_URL"], os.environ["ES_API_KEY"], os.environ["TARGET_URL"]
NEVER_BLOCK = [ipaddress.ip_network(x.strip()) for x in os.environ["NEVER_BLOCK"].split(",")]  # 없거나 틀리면 뜨지 않는다
TAGS = "kibana.alert.rule.tags"
ALERTS, INDEX = ".alerts-security.alerts-default", "lab-forwarder"
STATE = f"{INDEX}/_doc/state"
ERRORS = (OSError, ValueError, http.client.HTTPException)  # URLError, HTTPError, 시간 초과는 모두 OSError 다
POLL_SEC, HEARTBEAT_SEC, MAX_BACKOFF_SEC = 1, 10, 10
OVERLAP = timedelta(minutes=2)            # 알림 시각보다 늦게 검색되는 알림이 있어서, 이미 본 구간을 겹쳐 읽는다
# 이보다 오래 소식이 없으면 healthy: false. VM 은 30초마다 프로세스를 하나 띄우고(실험 011), 룰은 10초마다 돈다
EVENT_STALE_SEC, RULE_STALE_SEC, FORWARD_STALE_SEC = 60, 30, 30
FIELDS = {  # 연동마다 필드가 달라서, 앞에서부터 값이 있는 것을 쓴다
    "time": ["@timestamp"], "event_time": ["kibana.alert.original_time"],
    "rule_id": ["kibana.alert.rule.rule_id"], "rule": ["kibana.alert.rule.name"],
    "severity": ["kibana.alert.severity"], "risk_score": ["kibana.alert.risk_score"],
    "host": ["host.name"], "user": ["user.name", "process.user.name"], "source_ip": ["source.ip"],
    "destination_ip": ["destination.ip"], "destination_port": ["destination.port"],
    "process": ["process.executable", "process.name"], "command": ["process.command_line"], "parent": ["process.parent.executable"],
    "file": ["file.path"], "reason": ["kibana.alert.reason"],
}


def log(*args: object) -> None:
    print(f"{datetime.now(timezone.utc):%H:%M:%S}", *args, flush=True)


def now() -> datetime:
    return datetime.now(timezone.utc)


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def call(method: str, url: str, body: object = None, headers: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data, {"Content-Type": "application/json", **(headers or {})}, method=method)
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read() or b"{}")


def es(method: str, path: str, body: object = None) -> dict:
    return call(method, f"{ES}/{path}", body, {"Authorization": f"ApiKey {KEY}"})


def load() -> dict:
    try:
        return es("GET", STATE)["_source"]
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        if b"index_not_found" in e.read():
            # 알림 id 를 키로 저장한다. 필드로 등록되게 두면 1000개에서 저장이 거절되고, 전달이 10초에 1건으로 느려져 계속 밀린다 (실험 014)
            es("PUT", INDEX, {"mappings": {"dynamic": False}})
        # 처음 뜰 때는 지금부터 보낸다. 쌓여 있던 알림을 한꺼번에 쏟지 않는다
        state = {"cursor": now().isoformat(), "sent": {}}
        es("PUT", STATE, state)
        return state


def unsent(state: dict) -> list[dict]:
    since = (parse(state["cursor"]) - OVERLAP).isoformat()
    hits = es("POST", f"{ALERTS}/_search?ignore_unavailable=true", {
        "size": 200, "_source": False, "fields": [TAGS, *(f for names in FIELDS.values() for f in names)], "sort": [{"@timestamp": "asc"}],
        "query": {"bool": {
            "filter": [{"range": {"@timestamp": {"gte": since}}}],
            # building block: 순서를 보는 룰(EQL)이 재료마다 만드는 보조 알림. 화면에도 나오지 않는다
            "must_not": [{"exists": {"field": "kibana.alert.building_block_type"}}, {"ids": {"values": list(state["sent"])}}],
        }}})["hits"]["hits"]
    return [{"type": "alert", "id": h["_id"],
             **{k: next((h["fields"][f][0] for f in names if f in h["fields"]), None) for k, names in FIELDS.items()},
             **decide(h["fields"].get(TAGS, []), h["fields"].get("source.ip", []))} for h in hits]


def decide(tags: list[str], ips: list[str]) -> dict:
    """룰 태그로 대응을 정한다. 조금이라도 애매하면 자동으로 막지 않고 사람에게 넘긴다."""
    action = next((x.removeprefix("action:") for x in tags if x.startswith("action:")), "")
    if action != "block":
        return {"action": action if action == "log" else "review", "block_ip": None, "action_note": None}
    review = {"action": "review", "block_ip": None}
    if len(ips) != 1:
        return {**review, "action_note": "막을 IP 를 하나로 정할 수 없음"}
    try:
        ip = ipaddress.ip_address(ips[0])
    except ValueError:
        return {**review, "action_note": "IP 를 읽을 수 없음"}
    ip = getattr(ip, "ipv4_mapped", None) or ip  # ::ffff:10.0.0.1 로 적힌 내부 IP 도 걸러낸다
    if any(ip in net for net in NEVER_BLOCK):
        return {**review, "action_note": "자동 차단하지 않는 대역"}
    return {"action": "block", "block_ip": str(ip), "action_note": None}


def deliver(body: dict) -> None:
    call("POST", TARGET, body, {"Idempotency-Key": body["id"]})


def reason(e: Exception) -> str:
    return f"{e} {e.read()[:300].decode(errors='replace')}" if isinstance(e, urllib.error.HTTPError) else str(e)[:200]


def save(state: dict) -> None:
    """저장하지 못해도 알림은 계속 보낸다. 껐다 켜면 다시 보낼 뿐 빠지지 않는다. 대신 저장될 때까지 생존 신호가 이상이 된다."""
    try:
        es("PUT", STATE, state)
        progress.update(at=time.time(), unsaved=False)
    except ERRORS as e:
        if not progress["unsaved"]:
            log("위치를 저장하지 못함. 저장될 때까지 다시 시도:", reason(e))
        progress["unsaved"] = True


def forward(state: dict) -> None:
    for alert in unsent(state):
        try:
            deliver(alert)
        except urllib.error.HTTPError as e:
            if e.code >= 500 or e.code in (408, 429):
                raise
            # 다시 보내도 같은 답이 온다. 여기서 멈추면 뒤의 알림이 모두 막히므로 기록하고 넘어간다
            log("거절당해서 버림", e.code, alert["id"], alert["rule"])
        state["sent"][alert["id"]] = alert["time"]
        state["cursor"] = max(state["cursor"], alert["time"], key=parse)
        keep = parse(state["cursor"]) - OVERLAP
        state["sent"] = {k: v for k, v in state["sent"].items() if parse(v) >= keep}
        if not progress["unsaved"]:  # 이미 막혀 있으면 알림마다 기다리지 않는다. alerts 가 1초마다 다시 시도한다
            save(state)
        log("보냄", alert["action"], alert["block_ip"] or "", alert["severity"], alert["rule"])


def heartbeat() -> dict:
    """로그가 들어오는지, 룰이 도는지, 알림이 나가는지. 하나라도 멈추면 알림이 없어도 안전하다는 뜻이 아니다."""
    body: dict = {"type": "heartbeat", "id": f"heartbeat-{time.time():.0f}", "time": now().isoformat(), "healthy": False}
    try:
        hosts = es("POST", "logs-*/_search", {
            "size": 0, "query": {"range": {"event.ingested": {"gte": "now-1h"}}},
            "aggs": {"host": {"terms": {"field": "host.name", "size": 100}, "aggs": {"last": {"max": {"field": "event.ingested"}}}}},
        })["aggregations"]["host"]["buckets"]
        rule = es("POST", ".kibana-event-log-*/_search", {
            "size": 0, "query": {"bool": {"filter": [
                {"range": {"@timestamp": {"gte": "now-1h"}}}, {"term": {"event.provider": "alerting"}},
                {"term": {"event.action": "execute"}}, {"term": {"event.outcome": "success"}}]}},
            "aggs": {"last": {"max": {"field": "@timestamp"}}}})["aggregations"]["last"]["value"]
        body["last_event_age_sec"] = {b["key"]: round(time.time() - b["last"]["value"] / 1000) for b in hosts}
        body["last_rule_run_age_sec"] = round(time.time() - rule / 1000) if rule else None
        body["last_forward_age_sec"] = round(time.time() - progress["at"])
        body["healthy"] = (body["last_forward_age_sec"] <= FORWARD_STALE_SEC and bool(hosts) and max(body["last_event_age_sec"].values()) <= EVENT_STALE_SEC
                           and rule is not None and body["last_rule_run_age_sec"] <= RULE_STALE_SEC)
    except (OSError, KeyError, ValueError) as e:  # Elasticsearch 가 죽어도 "고장"이라는 신호는 보낸다
        body["error"] = str(e)[:200]
    return body


def retry(work, every: float) -> None:
    """work 를 every 초마다 부른다. 실패하면 간격을 늘려 가며 다시 부른다."""
    wait = 1
    while True:
        try:
            work()
            wait = 1
            time.sleep(every)
        except ERRORS as e:
            log(f"{work.__name__} 실패, {wait}초 뒤 다시 시도:", reason(e))
            time.sleep(wait)
            wait = min(wait * 2, MAX_BACKOFF_SEC)


def beat() -> None:
    deliver(heartbeat())


def alerts() -> None:
    if not state:
        state.update(load())
        log("이어서 보낼 위치", state["cursor"])
    if progress["unsaved"]:
        save(state)
    forward(state)
    if not progress["unsaved"]:
        progress["at"] = time.time()


state: dict = {}
progress = {"at": time.time(), "unsaved": False}  # 알림을 모두 보내고 위치까지 저장한 마지막 시각. 막힌 것을 생존 신호로 알린다

if __name__ == "__main__":
    log("시작", TARGET)
    # 따로 돌린다. 알림이 막혀도 생존 신호는 나가고, 생존 신호가 막혀도 알림은 나가야 한다
    threading.Thread(target=retry, args=(beat, HEARTBEAT_SEC), daemon=True).start()
    retry(alerts, POLL_SEC)
