"""Elastic Security 알림을 읽어서 윗단으로 보낸다 (실험 012). 보내는 방법과 형식은 deliver.py 에 있다 (실험 018).

무료 라이선스에서는 Kibana 가 webhook 을 보내지 못해서 만들었다.
- 보낸 것이 확인된 알림만 "보냄"으로 적는다. 그래서 빠지지는 않지만, 응답을 못 받으면 같은 알림을 다시 보낸다.
  받는 쪽은 id 로 중복을 걸러야 한다.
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
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, unquote_plus

from deliver import TARGET, Rejected, deliver
from neverblock import never_block, protected

ES, KEY = os.environ["ES_URL"], os.environ["ES_API_KEY"]
TAGS = "kibana.alert.rule.tags"
ALERTS, INDEX = ".alerts-security.alerts-default", "lab-forwarder"
STATE = f"{INDEX}/_doc/{os.environ.get('STATE_ID', 'state')}"  # 윗단이 여러 곳이면 하나씩 따로 띄우고 이 값을 다르게 준다
ERRORS = (OSError, ValueError, http.client.HTTPException)  # URLError, HTTPError, 시간 초과는 모두 OSError 다
POLL_SEC, HEARTBEAT_SEC, MAX_BACKOFF_SEC = 1, 10, 10
OVERLAP = timedelta(minutes=2)            # 알림 시각보다 늦게 검색되는 알림이 있어서, 이미 본 구간을 겹쳐 읽는다
# 이보다 오래 소식이 없으면 healthy: false. VM 은 30초마다 프로세스를 하나 띄우고(실험 011), 룰은 10초마다 돈다
EVENT_STALE_SEC, RULE_STALE_SEC, FORWARD_STALE_SEC = 60, 30, 30
# 웹 요청이 일으킨 알림은 접근 로그에서 요청을 찾아 붙인다 (실험 015)
LOOKUP, WEB_LOGS = "lookup:web", "logs-lab.web_access-*"
# Elastic Defend 의 시각은 실제와 다르다. 서버를 켤 때마다 달라져서(0.2초, 0.7초) 서버마다 재서 보정한다. 재지 못하면 넓게 본다
CLOCK_MARK, WEB_SLACK_SEC, CLOCK_UNKNOWN = "lab-clock", 0.05, (None, 2.0)
FOLLOW_UP_BUDGET_SEC = 1                  # 다시 찾을 것이 많아도 새 알림을 이보다 오래 세워 두지 않는다
WEB_WAIT_SEC, WEB_RETRY_SEC = 75, 5       # 접근 로그는 응답이 끝나야 남는다. 응답이 없으면 nginx 가 60초에 끊고 적는다
# 앱이 프로세스를 띄울 때 남긴 기록. 요청의 IP 와 일회용 번호가 같이 있어서 시각으로 짐작하지 않아도 된다 (실험 016, 017)
APP_LOGS, CHILD_ID = "logs-lab.process_start.otel-*", "APP_CHILD_ID="
PLACE = ("service", "container", "pod", "namespace")
NOT_FOUND = {"how": None, "confirmed": False, "ips": [], "request_count": 0, "requests": [], "clock_offset_sec": None, "trace_id": None, "app": None, "note": None}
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


def unsent(state: dict) -> Iterator[tuple[dict, list[str], list[str]]]:
    since = (parse(state["cursor"]) - OVERLAP).isoformat()
    hits = es("POST", f"{ALERTS}/_search?ignore_unavailable=true", {
        "size": 200, "_source": ["process.entity_id", "process.Ext.ancestry"], "fields": [TAGS, *(f for names in FIELDS.values() for f in names)], "sort": [{"@timestamp": "asc"}],
        "query": {"bool": {
            "filter": [{"range": {"@timestamp": {"gte": since}}}],
            # building block: 순서를 보는 룰(EQL)이 재료마다 만드는 보조 알림. 화면에도 나오지 않는다
            "must_not": [{"exists": {"field": "kibana.alert.building_block_type"}}, {"ids": {"values": list(state["sent"])}}],
        }}})["hits"]["hits"]
    for h in hits:  # 요청을 찾는 동안 뒤의 알림까지 기다리지 않게 하나씩 내보낸다
        tags = h["fields"].get(TAGS, [])
        alert = {"type": "alert", "id": h["_id"], **{k: next((h["fields"][f][0] for f in names if f in h["fields"]), None) for k, names in FIELDS.items()}}
        process = h.get("_source", {}).get("process", {})  # 자신과 조상. 셸이 다시 띄운 프로세스도 처음 띄운 요청까지 거슬러 올라간다
        lineage = [x for x in (process.get("entity_id"), *process.get("Ext", {}).get("ancestry", [])) if x]
        alert["web"] = find_request(alert, lineage, LOOKUP in tags)
        yield {**alert, **decide(tags, h["fields"].get("source.ip", []))}, tags, lineage


def ran_by(command: str, uri: str) -> bool:
    """실행된 명령이 요청 주소에 들어 있는가. 시각만 맞는 요청과 달리, 그 요청이 시킨 일이라는 근거가 된다."""
    script = command.split(" -c ", 1)[-1].strip()
    once = unquote_plus(uri)
    if len(script) >= 6 and (script in once or script in unquote_plus(once)):  # id, ls 처럼 짧은 것은 평범한 주소에도 들어 있다
        return True
    # 명령 삽입(host=1.1.1.1;whoami)은 요청 값이 명령의 일부가 된다. 셸의 특수 문자가 있는 값만 봐서 평범한 값은 거른다
    return any(len(v) >= 6 and set(v) & set(";|&`$\n") and v in script for _, v in parse_qsl(uri.partition("?")[2]))


def clock_offset(host: str) -> tuple[float | None, float]:
    """(Defend 시각 - 실제 시각, 여유). 서버가 15초마다 '지금 시각'을 인자로 붙여 띄우는 프로세스(lab-clock)로 잰다."""
    at, value = clocks.get(host, (0, CLOCK_UNKNOWN))
    if time.time() - at < WEB_RETRY_SEC:
        return value
    hits = es("POST", "logs-endpoint.events.process-*/_search?ignore_unavailable=true&allow_no_indices=true", {
        "size": 5, "_source": ["@timestamp", "process.args"], "sort": [{"@timestamp": "desc"}],
        "query": {"bool": {"filter": [{"term": {"host.name": host}}, {"term": {"process.args": CLOCK_MARK}}, {"term": {"process.name": "true"}},
                                      {"term": {"event.action": "exec"}}, {"range": {"@timestamp": {"gte": "now-5m"}}}]}}})["hits"]["hits"]
    gaps = sorted(parse(h["_source"]["@timestamp"]).timestamp() - float(h["_source"]["process"]["args"][-1]) for h in hits)
    value = (gaps[len(gaps) // 2], WEB_SLACK_SEC + gaps[-1] - gaps[0]) if gaps else CLOCK_UNKNOWN  # 시계가 흔들리면 그만큼 넓게 본다
    clocks[host] = (time.time(), value)
    return value


def app_records(lineage: list[str]) -> list[dict]:
    """이 프로세스나 조상을 앱이 띄웠다면, 앱이 그때 남긴 기록. 앱은 띄우는 프로세스마다 일회용 번호를 환경 변수로 붙인다."""
    if not lineage:
        return []

    def started(match: dict, size: int = 500) -> list[dict]:
        return [{**h["_source"]["process"], "at": h["_source"]["@timestamp"]} for h in es("POST", "logs-endpoint.events.process-*/_search?ignore_unavailable=true&allow_no_indices=true", {
            "size": size, "_source": ["@timestamp", "process.entity_id", "process.env_vars", "process.Ext.ancestry"], "sort": [{"@timestamp": "asc"}],
            "query": {"bool": {"filter": [match, {"term": {"event.action": "exec"}}]}}})["hits"]["hits"]]

    seen = started({"terms": {"process.entity_id": lineage}})
    if len(lineage) == 1:  # 순서를 보는 룰의 알림에는 조상이 적혀 있지 않다. 프로세스 이벤트에서 다시 읽는다
        lineage = lineage + next((p["Ext"]["ancestry"] for p in seen if p.get("Ext", {}).get("ancestry")), [])
        seen += started({"terms": {"process.entity_id": lineage[1:]}}) if lineage[1:] else []
    # 번호는 자식에게 물려지고, 셸을 얻은 공격자는 자식의 번호를 남의 것으로 바꿀 수 있다. 가장 먼 조상이 처음 실행될 때의 번호만 앱이 붙인 것이다
    marks: dict[str, tuple[str, str]] = {}
    for p in seen:
        for v in p.get("env_vars") or []:
            if v.startswith(CHILD_ID):
                marks.setdefault(p["entity_id"], (v, p["at"]))
    mark, at = next((marks[x] for x in reversed(lineage) if x in marks), (None, None))
    # 훔친 번호를 앱과 상관없는 프로세스에 붙일 수도 있다. 앱이 띄우기 전에는 아무도 번호를 모르므로, 진짜는 그 번호를 가장 먼저 쓴 프로세스다
    if not mark or started({"term": {"process.env_vars": mark}}, 1)[0]["at"] < at:
        return []
    names = {"ip": "client.address", "method": "http.request.method", "url": "url.path", "ended": "app.request.ended", "fetch_site": "app.request.fetch_site",
             "id": "app.request.id", "trace_id": "trace_id", "service": "service.name", "container": "container.id", "pod": "k8s.pod.name", "namespace": "k8s.namespace.name"}
    hits = es("POST", f"{APP_LOGS}/_search?ignore_unavailable=true&allow_no_indices=true", {
        "size": 50, "_source": False, "fields": list(names.values()), "sort": [{"@timestamp": "asc"}], "query": {"term": {"app.child.id": mark.removeprefix(CHILD_ID)}}})["hits"]["hits"]
    return [{k: h.get("fields", {}).get(f, [None])[0] for k, f in names.items()} for h in hits]


def from_app(records: list[dict]) -> dict:
    """앱의 기록에 있는 IP 가 웹 서버의 접근 로그와도 맞으면 confirmed.

    앱의 기록만으로는 부족하다. 뚫린 서버 안에서 앱에 직접 요청하면 IP 헤더를 마음대로 적을 수 있고,
    이미 끝난 요청(ended)의 정보가 작업 스레드에 남아 있으면 남의 IP 가 나온다. 둘 다 실험 016 에서 재현했다.
    """
    logs = {h["_source"]["web"]["id"]: h["_source"] for h in es("POST", f"{WEB_LOGS}/_search?ignore_unavailable=true&allow_no_indices=true", {
        "size": 50, "_source": ["source.ip", "http", "url.original", "web"],
        "query": {"terms": {"web.id": [r["id"] for r in records if r["id"]]}}})["hits"]["hits"]}
    requests = []
    for r in records:
        w = logs.get(r["id"])
        same = w is not None and w["source"]["ip"] == r["ip"]
        requests.append({**{k: v for k, v in r.items() if k not in PLACE}, "in_access_log": same, **({"url": w["url"]["original"][:500], "status": w["http"]["response"]["status_code"]} if same else {})})
    # 뚫린 서버는 가짜 기록도 보낼 수 있다. 접근 로그와 맞는 것이 하나라도 있으면 나머지는 버린다
    sure = [r for r in requests if r["in_access_log"] and not r["ended"]]
    picked = sure or requests
    ips = list(dict.fromkeys(r["ip"] for r in picked))
    # 로드밸런서나 k8s 노드가 바꿔 놓은 주소는 접근 로그와 맞아도 공격자가 아니다
    inside = not all(ipaddress.ip_address(ip).is_global for ip in ips)
    return {**NOT_FOUND, "how": "app", "confirmed": bool(sure) and len(ips) == 1 and not inside, "note": "내부 주소. 앞단이 바꾼 주소일 수 있음" if inside else None, "ips": ips, "request_count": len(picked), "requests": picked[:10],
            "trace_id": picked[0]["trace_id"], "app": {k: records[0][k] for k in PLACE}}  # 서버 이름만으로는 어느 컨테이너인지 모른다


def find_request(alert: dict, lineage: list[str], lookup: bool) -> dict | None:
    """알림을 일으킨 웹 요청. 앱의 기록에서 먼저 찾고, 없으면 셸이 뜬 시각에 처리 중이던 요청을 접근 로그에서 찾는다(lookup 인 룰만).

    찾지 못하거나 실패해도 알림은 보내야 하므로 오류를 밖으로 던지지 않는다."""
    try:
        records = app_records(lineage)
        if any(r["ip"] for r in records):
            return from_app([r for r in records if r["ip"]])
        if not lookup:
            return None
        offset, slack = clock_offset(alert["host"])
        at = parse(alert["event_time"]).timestamp() - (offset or 0)
        hits = es("POST", f"{WEB_LOGS}/_search?ignore_unavailable=true&allow_no_indices=true", {
            "size": 1000, "_source": ["source.ip", "http", "url.original", "web"],
            "runtime_mappings": {"start_ms": {"type": "long", "script": "if (doc['web.end_ms'].size() > 0) emit((long)(doc['web.end_ms'].value - doc['web.took'].value * 1000))"}},
            "query": {"bool": {"filter": [
                {"term": {"host.name": alert["host"]}}, {"range": {"start_ms": {"lte": int((at + slack) * 1000)}}},
                {"range": {"web.end_ms": {"gte": int((at - slack) * 1000), "lte": int((at + WEB_WAIT_SEC) * 1000)}}}]}}})["hits"]["hits"]
        found = []
        for w in (h["_source"] for h in hits):
            start = w["web"]["end_ms"] / 1000 - w["web"]["took"]
            found.append({"ip": w["source"]["ip"], "method": w["http"]["request"]["method"], "url": w["url"]["original"][:500], "status": w["http"]["response"]["status_code"],
                          "started": datetime.fromtimestamp(start, timezone.utc).isoformat(), "took_sec": w["web"]["took"], "gap_sec": round(at - start, 3),
                          "forwarded_for": w["web"]["forwarded_for"] or None, "by_command": ran_by(alert["command"] or "", w["url"]["original"])})
    except (*ERRORS, KeyError, TypeError) as e:
        log("요청을 찾지 못함:", alert["rule"], reason(e))
        return NOT_FOUND if lookup else None
    sure = [x for x in found if x["by_command"]]
    if records:  # 앱이 띄웠지만 처리 중인 요청이 없었다(큐, 새 스레드). 시각만 맞는 요청은 남의 것이다
        found = sure
    picked = sorted(sure or found, key=lambda x: abs(x["gap_sec"]))  # 시작하고 바로 셸을 띄운 것부터
    return {**NOT_FOUND, "how": "command" if sure else "time" if found else None, "ips": list(dict.fromkeys(x["ip"] for x in picked)),
            "request_count": len(picked), "requests": picked[:10], "clock_offset_sec": None if offset is None else round(offset, 3)}


def decide(tags: list[str], ips: list[str]) -> dict:
    """룰 태그로 대응을 정한다. 조금이라도 애매하면 자동으로 막지 않고 사람에게 넘긴다."""
    action = next((x.removeprefix("action:") for x in tags if x.startswith("action:")), "")
    if action != "block":
        return {"action": action if action == "log" else "review", "block_ip": None, "action_note": None}
    review = {"action": "review", "block_ip": None}
    if LOOKUP in tags:  # 공격자가 명령이 적힌 링크를 남이 열게 하면 그 사람의 IP 가 나온다 (실험 015 에서 재현)
        return {**review, "action_note": "웹 요청에서 찾은 IP 는 자동으로 막지 않음"}
    if len(ips) != 1:
        return {**review, "action_note": "막을 IP 를 하나로 정할 수 없음"}
    try:
        ip = ipaddress.ip_address(ips[0])
    except ValueError:
        return {**review, "action_note": "IP 를 읽을 수 없음"}
    ip = getattr(ip, "ipv4_mapped", None) or ip  # ::ffff:10.0.0.1 로 적힌 내부 IP 도 걸러낸다
    try:
        if protected(str(ip), never_block()):
            return {**review, "action_note": "자동 차단하지 않는 대역"}
    except (OSError, ValueError, KeyError) as e:  # 사람이 고치는 파일이라 틀릴 수 있다. 막지는 않지만 알림은 계속 보낸다
        return {**review, "action_note": f"막으면 안 되는 목록을 읽지 못함: {e}"}
    return {"action": "block", "block_ip": str(ip), "action_note": None}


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


def send(body: dict) -> None:
    try:
        deliver(body)
    except Rejected as e:
        # nginx 는 인증서가 만료됐을 때도 400 으로 답한다. 생존 신호까지 거절당하면 이 알림의 문제가 아니므로 버리지 않는다 (실험 019)
        deliver(heartbeat())
        # 이 알림만 거절당한 것이다. 여기서 멈추면 뒤의 알림이 모두 막힌다. 기록하고 넘어간다
        log("거절당해서 버림", e, body["id"], body["rule"])


def follow_up(state: dict) -> None:
    """접근 로그가 알림보다 늦게 남을 수 있다. 잠시 더 찾아보고, 찾은 IP 가 달라지면 이어서 보낸다."""
    pending, stop, changed = state.get("pending", {}), time.time() + FOLLOW_UP_BUDGET_SEC, False
    for key, p in sorted(pending.items(), key=lambda x: x[1]["next"]):
        if p["next"] > time.time() or time.time() > stop:
            break
        web = find_request(p, p.get("lineage", []), LOOKUP in p["tags"]) or NOT_FOUND
        if web["how"] and (web["how"], web["confirmed"], sorted(web["ips"])) != (p["how"], p.get("confirmed", False), sorted(p["ips"])):
            # 보내다 실패하면 같은 id 로 다시 보낸다. 받는 쪽이 중복을 거를 수 있다
            body = {"type": "web", "id": f"{key}:web{p['n'] + 1}", "alert_id": key, **{k: p[k] for k in ("rule_id", "rule", "host", "event_time")},
                    "web": web, **decide(p["tags"], [])}
            send(body)
            p.update(n=p["n"] + 1, how=web["how"], confirmed=web["confirmed"], ips=web["ips"])
            log("이어서 보냄", body["action"], body["block_ip"] or "", web["how"], len(web["ips"]), p["rule"])
        p["next"], changed = time.time() + WEB_RETRY_SEC, True
        if web["confirmed"] or web["how"] == "command" or time.time() > p["until"]:
            del pending[key]
    if changed and not progress["unsaved"]:
        save(state)


def forward(state: dict) -> None:
    for alert, tags, lineage in unsent(state):
        send(alert)
        if alert["web"] and not alert["web"]["confirmed"]:
            state.setdefault("pending", {})[alert["id"]] = {
                **{k: alert[k] for k in ("rule_id", "rule", "host", "event_time", "command")}, "tags": tags, "lineage": lineage, "n": 0,
                "how": alert["web"]["how"], "confirmed": False, "ips": alert["web"]["ips"], "next": time.time() + WEB_RETRY_SEC, "until": time.time() + WEB_WAIT_SEC}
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
        # 룰은 한 번에 만드는 알림 수가 정해져 있고 넘치면 버린다. 소음으로 진짜 공격을 묻을 수 있다. 최근 9분을 다시 읽어서 경고도 그만큼 남는다 (실험 015)
        body["alert_limit_hit"] = es("POST", ".kibana-event-log-*/_count", {"query": {"bool": {"filter": [
            {"range": {"@timestamp": {"gte": "now-1m"}}}, {"match_phrase": {"message": "maximum alert limit"}}]}}})["count"] > 0
        body["last_event_age_sec"] = {b["key"]: round(time.time() - b["last"]["value"] / 1000) for b in hosts}
        body["last_rule_run_age_sec"] = round(time.time() - rule / 1000) if rule else None
        body["last_forward_age_sec"] = round(time.time() - progress["at"])
        body["healthy"] = (not body["alert_limit_hit"] and body["last_forward_age_sec"] <= FORWARD_STALE_SEC and bool(hosts) and max(body["last_event_age_sec"].values()) <= EVENT_STALE_SEC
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
    follow_up(state)
    if not progress["unsaved"]:
        progress["at"] = time.time()


state: dict = {}
clocks: dict[str, tuple[float, tuple[float | None, float]]] = {}
progress = {"at": time.time(), "unsaved": False}  # 알림을 모두 보내고 위치까지 저장한 마지막 시각. 막힌 것을 생존 신호로 알린다

if __name__ == "__main__":
    log("시작", TARGET)
    # 따로 돌린다. 알림이 막혀도 생존 신호는 나가고, 생존 신호가 막혀도 알림은 나가야 한다
    threading.Thread(target=retry, args=(beat, HEARTBEAT_SEC), daemon=True).start()
    retry(alerts, POLL_SEC)
