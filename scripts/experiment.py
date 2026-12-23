"""계측 모드별 trace 구조 비교 실험 하네스 (stdlib only).

사전 조건
  1) docker compose -f infra/docker-compose.yml up -d
  2) ./gradlew bootJar -PotelMode=<mode> [-PjdbcObservation=true] && ./gradlew downloadAgent

사용 예
  python scripts/experiment.py micrometer agent both micrometer-jdbc                 # 실험 001
  python scripts/experiment.py micrometer micrometer-kafka-obs agent --tag 002 \
      --scenarios "client=builder&manual=observation"                             # 실험 002
  python scripts/experiment.py micrometer micrometer-ctx micrometer-vt micrometer-vt-ctx agent agent-vt \
      --tag 003 --scenarios /async-probe?kind=spring-async /async-probe?kind=virtual-thread \
      /async-probe?kind=vt-executor /async-probe?kind=completable-future          # 실험 003

  python scripts/experiment.py micrometer micrometer-vt agent agent-vt --tag 004 \
      --jvm-arg=-Dapp.scheduled.enabled=true --scenarios wait:7                    # 실험 004

  python scripts/experiment.py micrometer micrometer-noise-obs micrometer-noise-sampler agent agent-noise-disable \
      --tag 005 --jvm-arg=-Dapp.scheduled.enabled=true --scenarios mixed:12              # 실험 005

시나리오가 "mixed:<초>" 면 1초마다 3개 서비스 /actuator/health 를 호출하고 중간에 POST /orders 를 1건 보낸다.
시나리오가 "wait:<초>" 면 요청 없이 그 시간만큼 기다린다 (스케줄 작업 관측용).
시나리오가 "/" 로 시작하면 order-service 의 해당 경로로 POST 하고, 아니면 POST /orders?<시나리오> 로 보낸다.

각 모드마다 inventory/order 서비스를 jar 로 띄우고, 시나리오(builder / raw RestClient)별로
POST /orders 1건을 보낸 뒤 Collector file exporter(infra/otel-collector/data/traces.jsonl)에
새로 기록된 span 만 읽어 트리와 체크 결과를 출력한다. 결과 JSON 은 build/experiments/ 에 저장된다.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRACES = ROOT / "infra/otel-collector/data/traces.jsonl"
LOGS = ROOT / "infra/otel-collector/data/logs.jsonl"
METRICS = ROOT / "infra/otel-collector/data/metrics.jsonl"
AGENT = ROOT / "infra/agent/opentelemetry-javaagent.jar"
OUT = ROOT / "build/experiments"
SERVICES = {"inventory-service": 8092, "order-service": 8091, "notification-service": 8093}
KAFKA_OBS = ["-Dspring.kafka.template.observation-enabled=true", "-Dspring.kafka.listener.observation-enabled=true"]
VT = "-Dspring.threads.virtual.enabled=true"
CTX = "-Dapp.async.context-propagation=true"
# 모드 이름 → (jar 접미사, Spring 프로파일/Agent 여부 기준, 추가 JVM 옵션)
MODES = {
    "micrometer": ("micrometer", "micrometer", []),
    "micrometer-jdbc": ("micrometer-jdbc", "micrometer", []),
    "micrometer-kafka-obs": ("micrometer", "micrometer", KAFKA_OBS),
    "micrometer-ctx": ("micrometer", "micrometer", [CTX]),
    "micrometer-vt": ("micrometer", "micrometer", [VT]),
    "micrometer-vt-ctx": ("micrometer", "micrometer", [VT, CTX]),
    "micrometer-noise-obs": ("micrometer", "micrometer", [
        "-Dapp.noise.exclude-actuator=true", "-Dmanagement.observations.enable.tasks.scheduled.execution=false"]),
    "micrometer-noise-sampler": ("micrometer", "micrometer", ["-Dapp.noise.sampler=true"]),
    "agent": ("agent", "agent", []),
    "agent-noise-disable": ("agent", "agent", ["-Dotel.instrumentation.spring-scheduling.enabled=false"]),
    "agent-vt": ("agent", "agent", [VT]),
    "both": ("both", "both", []),
}
KIND = {0: "UNSPECIFIED", 1: "INTERNAL", 2: "SERVER", 3: "CLIENT", 4: "PRODUCER", 5: "CONSUMER"}
SCENARIOS = ("client=builder&manual=otel", "client=raw&manual=otel", "client=builder&manual=observation")
FLUSH_WAIT_SEC = 8  # BatchSpanProcessor 기본 schedule delay(5s) + 여유


def attrs(items: list[dict]) -> dict:
    out = {}
    for a in items or []:
        v = a.get("value", {})
        out[a["key"]] = next(iter(v.values()), None) if v else None
    return out


def read_new(path: Path, offset: int) -> list[dict]:
    if not path.exists():
        return []
    with path.open("rb") as f:
        f.seek(offset)
        data = f.read().decode("utf-8", errors="replace")
    return [json.loads(line) for line in data.splitlines() if line.strip()]


def size(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0


def flatten_spans(batches: list[dict]) -> list[dict]:
    spans = []
    for batch in batches:
        for rs in batch.get("resourceSpans", []):
            res = attrs(rs.get("resource", {}).get("attributes"))
            # Agent 는 process.*/host.* resource detector 를 기본 적용, Boot SDK 는 service.name + telemetry.sdk.* 만 보낸다
            source = "agent" if "process.runtime.name" in res else "boot-sdk"
            for ss in rs.get("scopeSpans", []):
                scope = ss.get("scope", {}).get("name", "")
                for s in ss.get("spans", []):
                    spans.append({
                        "service": res.get("service.name"),
                        "source": source,
                        "scope": scope,
                        "name": s["name"],
                        "kind": KIND.get(s.get("kind", 0), "?"),
                        "traceId": s["traceId"],
                        "spanId": s["spanId"],
                        "parentSpanId": s.get("parentSpanId", ""),
                        "links": [l.get("traceId", "")[:12] for l in s.get("links", [])],
                        "attributes": attrs(s.get("attributes")),
                    })
    return spans


def http(method: str, url: str, body: dict | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def wait_healthy(port: int, timeout: int = 120) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if http("GET", f"http://localhost:{port}/actuator/health")[0] == 200:
                return
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(1)
    raise RuntimeError(f"service on :{port} not healthy within {timeout}s")


def start(mode: str, java: str, log_dir: Path, jvm_args: list[str]) -> list[subprocess.Popen]:
    jar_suffix, base_mode, extra = MODES[mode]
    procs = []
    for svc in SERVICES:
        jar = ROOT / svc / "build/libs" / f"{svc}-{jar_suffix}.jar"
        if not jar.exists():
            raise FileNotFoundError(f"{jar} 없음: ./gradlew bootJar -PotelMode={base_mode}"
                                    + (" -PjdbcObservation=true" if jar_suffix.endswith("jdbc") else ""))
        cmd = [java]
        env = dict(os.environ)
        if base_mode in ("agent", "both"):
            cmd.append(f"-javaagent:{AGENT}")
            env.update({
                "OTEL_SERVICE_NAME": svc,
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318",
                "OTEL_METRIC_EXPORT_INTERVAL": "10000",
            })
        cmd += [f"-Dspring.profiles.active={base_mode}", *extra, *jvm_args, "-jar", str(jar)]
        log = (log_dir / f"{mode}-{svc}.log").open("w", encoding="utf-8")
        procs.append(subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=env, cwd=ROOT))
    for port in SERVICES.values():
        wait_healthy(port)
    wait_log(log_dir / f"{mode}-notification-service.log", "partitions assigned")
    return procs


def wait_log(path: Path, needle: str, timeout: int = 90) -> None:
    """Kafka consumer 가 파티션을 할당받기 전에 발행하면 소비 시점이 분석 창 밖으로 밀린다."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists() and needle in path.read_text(encoding="utf-8", errors="replace"):
            return
        time.sleep(1)
    raise RuntimeError(f"'{needle}' not found in {path.name} within {timeout}s")


def stop(procs: list[subprocess.Popen]) -> None:
    """Windows 의 terminate() 는 강제 종료라 consumer 가 group 을 떠나지 못한다
    (다음 실행이 session.timeout 45s 동안 파티션을 못 받음). actuator shutdown 으로 정상 종료한다."""
    for port in SERVICES.values():
        try:
            http("POST", f"http://localhost:{port}/actuator/shutdown")
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
    for p in procs:
        try:
            p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            p.terminate()
            p.wait(timeout=30)


def render_tree(spans: list[dict]) -> list[str]:
    by_id = {s["spanId"]: s for s in spans}
    children = defaultdict(list)
    roots = []
    for s in spans:
        (children[s["parentSpanId"]] if s["parentSpanId"] in by_id else roots).append(s)
    lines = []

    def walk(s, depth):
        db = " [db]" if is_db(s) else ""
        link = f" links→{s['links']}" if s["links"] else ""
        lines.append(f"{'  ' * depth}- {s['service']} {s['kind']:<8} {s['name']}{db}{link}  <{s['source']} | {s['scope']}>")
        for c in children[s["spanId"]]:
            walk(c, depth + 1)

    for r in roots:
        orphan = " (parent 미수신)" if r["parentSpanId"] else ""
        lines.append(f"trace {r['traceId'][:12]}…{orphan}")
        walk(r, 1)
    return lines


def is_db(span: dict) -> bool:
    a = span["attributes"]
    # Agent: db.system(.name) / datasource-micrometer: jdbc.datasource.* (scope 가 org.springframework.boot 라 scope 로는 구분 불가)
    return (any(k in a for k in ("db.system", "db.system.name", "jdbc.url")) or any(k.startswith("jdbc.") for k in a)
            or "jdbc" in span["scope"].lower())


def analyze(spans: list[dict]) -> dict:
    spans = [s for s in spans if not s["name"].startswith("diagnostics")]
    traces = defaultdict(list)
    for s in spans:
        traces[s["traceId"]].append(s)
    order_server = [s for s in spans if s["service"] == "order-service" and s["kind"] == "SERVER"]
    inv_server = [s for s in spans if s["service"] == "inventory-service" and s["kind"] == "SERVER"]
    manual = [s for s in spans if s["name"] == "inventory.reserve"]
    by_id = {s["spanId"]: s for s in spans}

    def parent_of(s):
        p = by_id.get(s["parentSpanId"])
        return f"{p['service']} {p['kind']} {p['name']}" if p else None

    return {
        "trace_count": len(traces),
        "single_trace_across_services": any(
            {"order-service", "inventory-service"} <= {s["service"] for s in t} for t in traces.values()),
        "order_server_spans": len(order_server),
        "inventory_server_spans": len(inv_server),
        "inventory_server_parents": [parent_of(s) for s in inv_server],
        "manual_span_count": len(manual),
        "manual_span_parents": [parent_of(s) for s in manual],
        "client_spans_under_manual": [
            f"{s['service']} {s['name']} <{s['source']}>" for s in spans
            if s["kind"] == "CLIENT" and s["parentSpanId"] in {m["spanId"] for m in manual}],
        "db_spans": {svc: sum(1 for s in spans if s["service"] == svc and is_db(s)) for svc in SERVICES},
        "services_in_order_trace": sorted({s["service"] for t in traces.values()
                                           if any(x in order_server for x in t) for s in t}),
        "kafka": kafka_summary(spans, traces, order_server, parent_of),
        "scheduled": scheduled_summary(traces),
        "noise": noise_summary(traces),
        "async": [{
            "kind": s["attributes"].get("app.async.kind"),
            "thread": s["attributes"].get("app.thread.name"),
            "virtual": s["attributes"].get("app.thread.virtual"),
            "parent": parent_of(s),
            "in_server_trace": s["traceId"] in {o["traceId"] for o in order_server},
            "inherited_trace_id_valid": s["attributes"].get("app.inherited.trace_id", "0").strip("0") != "",
        } for s in spans if s["name"] == "async.work"],
        "sources": sorted({s["source"] for s in spans}),
    }


def run_mixed(seconds: int) -> tuple[int, str]:
    """probe 처럼 1초마다 health 를 호출하고, 중간에 업무 요청 1건."""
    status, body = 0, ""
    for i in range(seconds):
        for port in SERVICES.values():
            http("GET", f"http://localhost:{port}/actuator/health")
        if i == seconds // 2:
            status, body = http("POST", "http://localhost:8091/orders?client=builder&manual=observation",
                                {"productId": 1, "quantity": 1})
        time.sleep(1)
    return status, body


def noise_summary(traces: dict) -> dict:
    """trace 를 root 기준으로 health / scheduled / business / other 로 분류해 센다."""
    counts = {"health": 0, "scheduled": 0, "business": 0, "other": 0}
    other_roots, business_reaches_inventory = set(), []
    for t in traces.values():
        ids = {s["spanId"] for s in t}
        roots = [s for s in t if s["parentSpanId"] not in ids]
        if any(s["service"] == "order-service" and s["kind"] == "SERVER" and "/orders" in s["name"] for s in t):
            counts["business"] += 1
            business_reaches_inventory.append(
                any(s["service"] == "inventory-service" and s["kind"] == "SERVER" for s in t))
        elif any(r["kind"] == "SERVER" and "/actuator" in r["name"] for r in roots):
            counts["health"] += 1
        elif any(r["name"].startswith(("task ", "StockSyncJob.")) for r in roots):
            counts["scheduled"] += 1
        else:
            counts["other"] += 1
            other_roots.update(f"{r['service']} {r['kind']} {r['name']}" for r in roots)
    return {**counts, "business_reaches_inventory": business_reaches_inventory,
            "other_roots": sorted(other_roots)[:10]}


def metrics_summary(batches: list[dict]) -> dict:
    """노이즈 설정이 메트릭까지 지우는지 확인: http server 메트릭의 경로 값과 scheduled 메트릭 존재 여부."""
    out = defaultdict(lambda: {"http_server_paths": set(), "scheduled_metrics": set()})
    for b in batches:
        for rm in b.get("resourceMetrics", []):
            svc = attrs(rm.get("resource", {}).get("attributes")).get("service.name")
            for sm in rm.get("scopeMetrics", []):
                for m in sm.get("metrics", []):
                    name = m["name"]
                    if "scheduled" in name:
                        out[svc]["scheduled_metrics"].add(name)
                    if name in ("http.server.requests", "http.server.request.duration"):
                        for kind in ("sum", "gauge", "histogram", "exponentialHistogram", "summary"):
                            for dp in m.get(kind, {}).get("dataPoints", []):
                                a = attrs(dp.get("attributes"))
                                out[svc]["http_server_paths"].add(str(a.get("uri") or a.get("http.route")))
    return {svc: {k: sorted(v) for k, v in d.items()} for svc, d in out.items()}


def scheduled_summary(traces: dict) -> dict:
    """요청 없이 order-service 에서 시작된(root 가 SERVER 가 아닌) trace = 스케줄 실행."""
    runs = []
    for trace_id, t in traces.items():
        ids = {s["spanId"] for s in t}
        roots = [s for s in t if s["parentSpanId"] not in ids]
        root = next((r for r in roots if r["service"] == "order-service" and r["kind"] != "SERVER"), None)
        if root is None:
            continue
        runs.append({
            "trace": trace_id[:12],
            "complete": root["parentSpanId"] == "",
            "root": f"{root['kind']} {root['name']} <{root['source']} | {root['scope']}>",
            "spans": len(t),
            "reaches_inventory": any(s["service"] == "inventory-service" and s["kind"] == "SERVER" for s in t),
            "db_spans": sum(1 for s in t if is_db(s)),
        })
    return {
        "trace_count": len(runs),
        "complete_traces": sum(r["complete"] for r in runs),
        "root_names": sorted({r["root"] for r in runs}),
        "all_reach_inventory": all(r["reaches_inventory"] for r in runs if r["complete"]) if runs else None,
        "runs": runs,
    }


def kafka_summary(spans, traces, order_server, parent_of) -> dict:
    producers = [s for s in spans if s["kind"] == "PRODUCER"]
    consumers = [s for s in spans if s["kind"] == "CONSUMER"]
    order_traces = {s["traceId"] for s in order_server}
    notif = [s for s in spans if s["service"] == "notification-service"]
    return {
        "producer_spans": [f"{s['service']} {s['name']} <{s['source']} | {s['scope']}>" for s in producers],
        "consumer_spans": [f"{s['service']} {s['name']} <{s['source']} | {s['scope']}>" for s in consumers],
        "consumer_parents": [parent_of(s) for s in consumers],
        "consumer_links": [s["links"] for s in consumers if s["links"]],
        "notification_span_count": len(notif),
        "notification_in_order_trace": any(s["traceId"] in order_traces for s in notif),
    }


def log_lines(log_dir: Path, mode: str, needle: str) -> list[str]:
    lines = []
    for svc in SERVICES:
        p = log_dir / f"{mode}-{svc}.log"
        if p.exists():
            lines += [l.rstrip()[:240] for l in p.read_text(encoding="utf-8", errors="replace").splitlines() if needle in l]
    return lines


def otlp_log_records(batches: list[dict]) -> list[dict]:
    recs = []
    for b in batches:
        for rl in b.get("resourceLogs", []):
            svc = attrs(rl.get("resource", {}).get("attributes")).get("service.name")
            for sl in rl.get("scopeLogs", []):
                for r in sl.get("logRecords", []):
                    body = next(iter(r.get("body", {}).values()), "")
                    if "order placed" in str(body) or "reserve productId" in str(body):
                        recs.append({"service": svc, "traceId": r.get("traceId", ""), "body": str(body)[:80]})
    return recs


def run_mode(mode: str, java: str, scenarios: list[str], tag: str, jvm_args: list[str]) -> dict:
    log_dir = OUT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n{'=' * 80}\nMODE: {mode}\n{'=' * 80}")
    procs = start(mode, java, log_dir, jvm_args)
    result = {"mode": mode, "scenarios": {}}
    try:
        time.sleep(FLUSH_WAIT_SEC)  # 기동 시점 span(seed 쿼리, health 체크) 을 분석 범위 밖으로 밀어낸다
        for scenario in scenarios:
            t_off, l_off, m_off = size(TRACES), size(LOGS), size(METRICS)
            if scenario.startswith("mixed:"):
                status, body = run_mixed(int(scenario.split(":", 1)[1]))
            elif scenario.startswith("wait:"):
                time.sleep(int(scenario.split(":", 1)[1]))
                status, body = 0, "(no request)"
            else:
                path = scenario if scenario.startswith("/") else f"/orders?{scenario}"
                status, body = http("POST", f"http://localhost:8091{path}", {"productId": 1, "quantity": 1})
            time.sleep(FLUSH_WAIT_SEC)
            spans = flatten_spans(read_new(TRACES, t_off))
            summary = analyze(spans)
            summary["http"] = f"{status} {body}"
            summary["otlp_logs"] = otlp_log_records(read_new(LOGS, l_off))
            summary["metrics"] = metrics_summary(read_new(METRICS, m_off))
            result["scenarios"][scenario] = {"summary": summary, "tree": render_tree(
                [s for s in spans if not s["name"].startswith("diagnostics")])}
            print(f"\n--- scenario: {scenario} → {summary['http']}")
            print("\n".join(result["scenarios"][scenario]["tree"]))
            print(json.dumps({k: v for k, v in summary.items() if k != "http"}, ensure_ascii=False, indent=2))
        result["diagnostics"] = {svc: json.loads(http("GET", f"http://localhost:{port}/debug/otel")[1])
                                 for svc, port in SERVICES.items()}
        print("\n--- /debug/otel")
        print(json.dumps(result["diagnostics"], ensure_ascii=False, indent=2))
    finally:
        stop(procs)
    result["app_log_lines"] = (log_lines(log_dir, mode, "order placed") + log_lines(log_dir, mode, "reserve productId")
                               + log_lines(log_dir, mode, "order event received") + log_lines(log_dir, mode, "async work")
                               + log_lines(log_dir, mode, "scheduled tick")
                               + log_lines(log_dir, mode, "sampler saw root"))
    print("\n--- 애플리케이션 로그 (traceId/spanId 상관관계 확인)")
    print("\n".join(result["app_log_lines"]))
    (OUT / f"{tag + '-' if tag else ''}{mode}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("modes", nargs="+", choices=list(MODES))
    parser.add_argument("--scenarios", nargs="+", default=list(SCENARIOS), help="POST /orders 쿼리스트링 목록")
    parser.add_argument("--tag", default="", help="결과 파일 접두사 (예: 002)")
    parser.add_argument("--flush-wait", type=int, default=FLUSH_WAIT_SEC,
                        help="요청 후 span 수집 대기(초). Collector tail_sampling 사용 시 decision_wait 만큼 늘린다")
    parser.add_argument("--jvm-arg", action="append", default=[], help="모든 서비스에 추가할 JVM 옵션 (--jvm-arg=-Dk=v)")
    parser.add_argument("--java", default=str(Path(os.environ["JAVA_HOME"]) / "bin/java") if "JAVA_HOME" in os.environ else "java")
    args = parser.parse_args()
    globals()["FLUSH_WAIT_SEC"] = args.flush_wait
    for mode in args.modes:
        run_mode(mode, args.java, args.scenarios, args.tag, args.jvm_arg)


if __name__ == "__main__":
    sys.exit(main())
