"""계측 모드별 trace 구조 비교 실험 하네스 (stdlib only).

사전 조건
  1) docker compose -f infra/docker-compose.yml up -d
  2) ./gradlew bootJar -PotelMode=<mode> [-PjdbcObservation=true] && ./gradlew downloadAgent

사용 예
  python scripts/experiment.py micrometer agent both micrometer-jdbc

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
AGENT = ROOT / "infra/agent/opentelemetry-javaagent.jar"
OUT = ROOT / "build/experiments"
SERVICES = {"inventory-service": 8092, "order-service": 8091}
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


def start(mode: str, java: str, log_dir: Path) -> list[subprocess.Popen]:
    base_mode, _, variant = mode.partition("-")
    procs = []
    for svc in SERVICES:
        jar = ROOT / svc / "build/libs" / f"{svc}-{mode}.jar"
        if not jar.exists():
            raise FileNotFoundError(f"{jar} 없음: ./gradlew bootJar -PotelMode={base_mode}"
                                    + (" -PjdbcObservation=true" if variant == "jdbc" else ""))
        cmd = [java]
        env = dict(os.environ)
        if base_mode in ("agent", "both"):
            cmd.append(f"-javaagent:{AGENT}")
            env.update({
                "OTEL_SERVICE_NAME": svc,
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318",
                "OTEL_METRIC_EXPORT_INTERVAL": "10000",
            })
        cmd += [f"-Dspring.profiles.active={base_mode}", "-jar", str(jar)]
        log = (log_dir / f"{mode}-{svc}.log").open("w", encoding="utf-8")
        procs.append(subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=env, cwd=ROOT))
    for port in SERVICES.values():
        wait_healthy(port)
    return procs


def render_tree(spans: list[dict]) -> list[str]:
    by_id = {s["spanId"]: s for s in spans}
    children = defaultdict(list)
    roots = []
    for s in spans:
        (children[s["parentSpanId"]] if s["parentSpanId"] in by_id else roots).append(s)
    lines = []

    def walk(s, depth):
        db = " [db]" if is_db(s) else ""
        lines.append(f"{'  ' * depth}- {s['service']} {s['kind']:<8} {s['name']}{db}  <{s['source']} | {s['scope']}>")
        for c in children[s["spanId"]]:
            walk(c, depth + 1)

    for r in roots:
        orphan = " (parent 미수신)" if r["parentSpanId"] else ""
        lines.append(f"trace {r['traceId'][:12]}…{orphan}")
        walk(r, 1)
    return lines


def is_db(span: dict) -> bool:
    a = span["attributes"]
    return any(k in a for k in ("db.system", "db.system.name", "jdbc.url")) or "jdbc" in span["scope"].lower()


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
        "sources": sorted({s["source"] for s in spans}),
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


def run_mode(mode: str, java: str) -> dict:
    log_dir = OUT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n{'=' * 80}\nMODE: {mode}\n{'=' * 80}")
    procs = start(mode, java, log_dir)
    result = {"mode": mode, "scenarios": {}}
    try:
        time.sleep(FLUSH_WAIT_SEC)  # 기동 시점 span(seed 쿼리, health 체크) 을 분석 범위 밖으로 밀어낸다
        for scenario in SCENARIOS:
            t_off, l_off = size(TRACES), size(LOGS)
            status, body = http("POST", f"http://localhost:8091/orders?{scenario}", {"productId": 1, "quantity": 1})
            time.sleep(FLUSH_WAIT_SEC)
            spans = flatten_spans(read_new(TRACES, t_off))
            summary = analyze(spans)
            summary["http"] = f"{status} {body}"
            summary["otlp_logs"] = otlp_log_records(read_new(LOGS, l_off))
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
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=30)
    result["app_log_lines"] = log_lines(log_dir, mode, "order placed") + log_lines(log_dir, mode, "reserve productId")
    print("\n--- 애플리케이션 로그 (traceId/spanId 상관관계 확인)")
    print("\n".join(result["app_log_lines"]))
    (OUT / f"{mode}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("modes", nargs="+", choices=["micrometer", "agent", "both", "micrometer-jdbc"])
    parser.add_argument("--java", default=str(Path(os.environ["JAVA_HOME"]) / "bin/java") if "JAVA_HOME" in os.environ else "java")
    args = parser.parse_args()
    for mode in args.modes:
        run_mode(mode, args.java)


if __name__ == "__main__":
    sys.exit(main())
