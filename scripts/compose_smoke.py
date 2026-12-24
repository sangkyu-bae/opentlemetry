"""docker compose 로 띄운 전체 스택 스모크 테스트 (stdlib only).

사용 예
  python -I scripts/compose_smoke.py                       # 기본: 주문 흐름 (HTTP → inventory → Kafka → notification)
  python -I scripts/compose_smoke.py --mode agent          # 실행 중인 계측 모드가 agent 인지도 확인
  python -I scripts/compose_smoke.py --async --scheduled   # @Async 전파, 스케줄 trace 까지 확인

판정은 서비스 로그가 아니라 Tempo 에 저장된 trace 로 한다 (어느 계측 모드에서도 같은 방법).
모든 확인이 통과하면 종료 코드 0, 하나라도 실패하면 1.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SERVICES = {"order-service": 8091, "inventory-service": 8092, "notification-service": 8093}
TEMPO = "http://localhost:3200"
KIND = {"SPAN_KIND_SERVER": "SERVER", "SPAN_KIND_CLIENT": "CLIENT", "SPAN_KIND_PRODUCER": "PRODUCER",
        "SPAN_KIND_CONSUMER": "CONSUMER", "SPAN_KIND_INTERNAL": "INTERNAL"}


def http(method: str, url: str, body: dict | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def wait_healthy(timeout: int) -> None:
    for svc, port in SERVICES.items():
        deadline = time.time() + timeout
        while True:
            try:
                if http("GET", f"http://localhost:{port}/actuator/health")[0] == 200:
                    break
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                pass
            if time.time() > deadline:
                raise SystemExit(f"FAIL {svc}(:{port}) 가 {timeout}초 안에 healthy 가 되지 않음 → docker compose logs {svc}")
            time.sleep(2)
        print(f"  ok  {svc} healthy")


def trace_spans(trace_id: str) -> list[dict]:
    status, body = http("GET", f"{TEMPO}/api/traces/{trace_id}")
    if status != 200:
        return []
    spans = []
    data = json.loads(body)
    for batch in data.get("batches", data.get("resourceSpans", [])):
        svc = next((a["value"].get("stringValue") for a in batch["resource"]["attributes"]
                    if a["key"] == "service.name"), "?")
        for ss in batch.get("scopeSpans", []):
            for s in ss.get("spans", []):
                spans.append({"service": svc, "kind": KIND.get(s.get("kind"), s.get("kind")), "name": s["name"]})
    return spans


def poll_trace(trace_id: str, predicate, timeout: int) -> list[dict]:
    deadline = time.time() + timeout
    spans: list[dict] = []
    while time.time() < deadline:
        spans = trace_spans(trace_id)
        if spans and predicate(spans):
            return spans
        time.sleep(3)
    return spans


def search(service: str, since: float, limit: int = 50) -> list[dict]:
    query = urllib.parse.urlencode({"tags": f"service.name={service}", "start": int(since) - 1,
                                    "end": int(time.time()) + 1, "limit": limit})
    status, body = http("GET", f"{TEMPO}/api/search?{query}")
    return json.loads(body).get("traces", []) if status == 200 else []


def show(spans: list[dict]) -> None:
    for s in spans:
        print(f"        {s['service']:22} {s['kind']:9} {s['name']}")


def check_mode(expected: str | None) -> bool:
    diag = json.loads(http("GET", "http://localhost:8091/debug/otel")[1])
    agent = diag.get("javaAgentAttached")
    actual = "agent" if agent else "micrometer"
    print(f"  ..  실행 중인 계측 모드: {actual} (profiles={diag.get('activeProfiles')}, javaAgentAttached={agent})")
    if expected and expected != actual:
        print(f"  FAIL 기대한 모드는 {expected}")
        return False
    return True


def check_order_flow(timeout: int) -> bool:
    since = time.time()
    status, body = http("POST", "http://localhost:8091/orders?client=builder&manual=observation",
                        {"productId": 1, "quantity": 1})
    print(f"  ..  POST /orders → {status} {body}")
    if status != 200:
        return False

    wanted = {"order-service", "inventory-service", "notification-service"}
    deadline = time.time() + timeout
    while time.time() < deadline:
        for t in search("order-service", since):
            if "/orders" not in t.get("rootTraceName", ""):
                continue
            spans = poll_trace(t["traceID"], lambda sp: wanted <= {s["service"] for s in sp}
                               and {"PRODUCER", "CONSUMER"} <= {s["kind"] for s in sp}, timeout=15)
            ok = wanted <= {s["service"] for s in spans} and {"PRODUCER", "CONSUMER"} <= {s["kind"] for s in spans}
            print(f"  {'ok' if ok else 'FAIL'}  주문 trace {t['traceID']}: 서비스 3개 + Kafka PRODUCER/CONSUMER 가 한 trace")
            show(spans)
            return ok
        time.sleep(3)
    print("  FAIL Tempo 에서 주문 trace 를 찾지 못함")
    return False


def check_async(timeout: int) -> bool:
    status, body = http("POST", "http://localhost:8091/async-probe?kind=spring-async")
    trace_id = json.loads(body).get("requestTraceId", "") if status == 200 else ""
    print(f"  ..  POST /async-probe?kind=spring-async → {status}, requestTraceId={trace_id}")
    spans = poll_trace(trace_id, lambda sp: any(s["name"] == "async.work" for s in sp), timeout)
    ok = any(s["name"] == "async.work" for s in spans)
    print(f"  {'ok' if ok else 'FAIL'}  @Async 작업(async.work)이 요청 trace 안에 있음")
    show(spans)
    return ok


def check_scheduled(timeout: int) -> bool:
    since = time.time()
    deadline = time.time() + timeout
    while time.time() < deadline:
        runs = [t for t in search("order-service", since)
                if t.get("rootTraceName", "").startswith(("task ", "StockSyncJob."))]
        if len(runs) >= 2:
            ids = {t["traceID"] for t in runs}
            print(f"  ok  스케줄 실행 trace {len(runs)}개, 모두 다른 traceId ({len(ids) == len(runs)})"
                  f" root={runs[0]['rootTraceName']}")
            return len(ids) == len(runs)
        time.sleep(3)
    print("  FAIL 스케줄 trace 를 찾지 못함 (APP_SCHEDULED_ENABLED=true 로 띄웠는지 확인)")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=["micrometer", "agent"], help="기대하는 계측 모드")
    parser.add_argument("--async", dest="check_async", action="store_true", help="@Async 전파 확인")
    parser.add_argument("--scheduled", action="store_true", help="스케줄 trace 확인 (APP_SCHEDULED_ENABLED=true 필요)")
    parser.add_argument("--timeout", type=int, default=60, help="각 확인의 최대 대기(초)")
    args = parser.parse_args()

    print("[1] 서비스 health")
    wait_healthy(timeout=180)
    results = []
    print("[2] 계측 모드")
    results.append(check_mode(args.mode))
    print("[3] 주문 흐름 trace (HTTP → inventory → Kafka → notification)")
    results.append(check_order_flow(args.timeout))
    if args.check_async:
        print("[4] @Async 전파")
        results.append(check_async(args.timeout))
    if args.scheduled:
        print("[5] @Scheduled trace")
        results.append(check_scheduled(args.timeout))

    passed = all(results)
    print(f"\n결과: {'PASS' if passed else 'FAIL'} ({sum(results)}/{len(results)})")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
