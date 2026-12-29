"""Elastic Security 알림을 읽어서 윗단으로 보낸다 (stdlib only, 실험 012).

무료 라이선스에서는 Kibana 가 webhook 을 보내지 못해서 만들었다.
- 보낸 것이 확인된 알림만 "보냄"으로 적는다. 그래서 빠지지는 않지만, 응답을 못 받으면 같은 알림을 다시 보낸다.
  받는 쪽은 id(= Idempotency-Key 헤더)로 중복을 걸러야 한다.
- 어디까지 보냈는지는 Elasticsearch 에 적어 둔다. 다시 떠도 이어서 보낸다.
- 조용한 것과 고장 난 것을 구분하도록 10초마다 생존 신호를 보낸다.
"""
import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

ES, KEY, TARGET = os.environ["ES_URL"], os.environ["ES_API_KEY"], os.environ["TARGET_URL"]
ALERTS, STATE = ".alerts-security.alerts-default", "lab-forwarder/_doc/state"
POLL_SEC, HEARTBEAT_SEC, MAX_BACKOFF_SEC = 1, 10, 10
OVERLAP = timedelta(minutes=2)            # 알림 시각보다 늦게 검색되는 알림이 있어서, 이미 본 구간을 겹쳐 읽는다
# 이보다 오래 소식이 없으면 healthy: false. VM 은 30초마다 프로세스를 하나 띄우고(실험 011), 룰은 10초마다 돈다
EVENT_STALE_SEC, RULE_STALE_SEC = 60, 30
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
        # 처음 뜰 때는 지금부터 보낸다. 쌓여 있던 알림을 한꺼번에 쏟지 않는다
        state = {"cursor": now().isoformat(), "sent": {}}
        es("PUT", STATE, state)
        return state


def unsent(state: dict) -> list[dict]:
    since = (parse(state["cursor"]) - OVERLAP).isoformat()
    hits = es("POST", f"{ALERTS}/_search?ignore_unavailable=true", {
        "size": 200, "_source": False, "fields": [f for names in FIELDS.values() for f in names], "sort": [{"@timestamp": "asc"}],
        "query": {"bool": {
            "filter": [{"range": {"@timestamp": {"gte": since}}}],
            # building block: 순서를 보는 룰(EQL)이 재료마다 만드는 보조 알림. 화면에도 나오지 않는다
            "must_not": [{"exists": {"field": "kibana.alert.building_block_type"}}, {"ids": {"values": list(state["sent"])}}],
        }}})["hits"]["hits"]
    return [{"type": "alert", "id": h["_id"],
             **{k: next((h["fields"][f][0] for f in names if f in h["fields"]), None) for k, names in FIELDS.items()}} for h in hits]


def deliver(body: dict) -> None:
    call("POST", TARGET, body, {"Idempotency-Key": body["id"]})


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
        es("PUT", STATE, state)
        log("보냄", alert["severity"], alert["rule"])


def heartbeat() -> dict:
    """로그가 계속 들어오는지, 룰이 계속 도는지. 둘 중 하나라도 멈추면 알림이 없어도 안전하다는 뜻이 아니다."""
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
        body["healthy"] = (bool(hosts) and max(body["last_event_age_sec"].values()) <= EVENT_STALE_SEC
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
        except (OSError, ValueError, http.client.HTTPException) as e:  # URLError, HTTPError, 시간 초과는 모두 OSError 다
            log(f"{work.__name__} 실패, {wait}초 뒤 다시 시도:", str(e)[:200])
            time.sleep(wait)
            wait = min(wait * 2, MAX_BACKOFF_SEC)


def beat() -> None:
    deliver(heartbeat())


def alerts() -> None:
    if not state:
        state.update(load())
        log("이어서 보낼 위치", state["cursor"])
    forward(state)


state: dict = {}

if __name__ == "__main__":
    log("시작", TARGET)
    # 따로 돌린다. 알림이 막혀도 생존 신호는 나가고, 생존 신호가 막혀도 알림은 나가야 한다
    threading.Thread(target=retry, args=(beat, HEARTBEAT_SEC), daemon=True).start()
    retry(alerts, POLL_SEC)
