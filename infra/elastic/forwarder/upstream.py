"""시험용 윗단. 받은 것을 파일에 적고 화면에 한 줄씩 찍는다 (stdlib only, 실험 012).

PUT /mode/ok    정상
PUT /mode/fail  503 으로 거절한다
PUT /mode/drop  받아서 처리했지만 응답을 주지 않고 끊는다 (보낸 쪽은 실패로 알고 다시 보낸다)
GET /received?since=<초>  그 시각 뒤에 받은 것 (없으면 모두)
GET /           최근 1시간에 받은 알림을 2초마다 갱신해서 보여 주는 화면 (http://localhost:8099)
"""
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STORE = Path("/tmp/received.jsonl")
mode = "ok"
# 알림에는 공격자가 정한 글자(명령, 파일 이름)가 들어 있다. HTML 로 해석되지 않게 textContent 로만 넣는다
PAGE = """<!doctype html><html lang="ko"><meta charset="utf-8"><title>윗단이 받은 알림</title>
<style>
body{font:15px/1.5 system-ui,"Malgun Gothic",sans-serif;margin:24px;color:#1a1c21;background:#fff}
h1{font-size:22px;margin:0 0 12px} #beat{padding:10px 14px;border-radius:6px;margin-bottom:16px;font-weight:600}
.good{background:#dff3e8;color:#0b5a37} .bad{background:#fbe0dd;color:#8f1d12}
table{border-collapse:collapse;width:100%} th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #d9dde5;vertical-align:top}
th{background:#f3f5f9;position:sticky;top:0} td.what{font-family:Consolas,monospace;font-size:13px;word-break:break-all}
td:nth-child(-n+3),th:nth-child(-n+3){white-space:nowrap}
.block{background:#a3190c;color:#fff;font-weight:700} .review{background:#ffe9b8;color:#5c3c00;font-weight:700} .log{color:#4a5160}
.critical,.high{color:#a3190c;font-weight:700} .medium{color:#8a5a00;font-weight:700} .low{color:#4a5160}
</style><h1>윗단이 최근 1시간에 받은 알림 <span id="n"></span></h1><div id="beat">불러오는 중</div>
<p id="sum"></p>
<table><thead><tr><th>받은 시각<th>대응<th>심각도<th>룰<th>서버<th>사용자<th>출발 IP<th>무엇을</tr></thead><tbody id="rows"></tbody></table>
<script>
async function draw(){
  const beat=document.getElementById("beat");
  try{
    const all=await (await fetch("/received?since="+(Date.now()/1000-3600))).json(), alerts=all.filter(x=>x.type==="alert"), last=all.filter(x=>x.type==="heartbeat").pop();
    // 접근 로그를 늦게 찾으면 같은 알림의 IP 가 나중에 온다 (실험 015)
    const byId=new Map(alerts.map(x=>[x.id,x]));
    for(const x of all) if(x.type==="web"&&byId.has(x.alert_id)) Object.assign(byId.get(x.alert_id),{web:x.web,action:x.action,block_ip:x.block_ip});
    const from=x=>x.source_ip||(!x.web||!x.web.ips.length?null:x.web.confirmed?"확인됨 "+x.web.ips[0]:x.web.how==="app"?"확인 안 됨 "+x.web.ips.join(", "):x.web.how==="command"?"추정 "+x.web.ips.join(", "):"후보 "+x.web.ips.length+"개: "+x.web.ips.slice(0,3).join(", "));
    document.getElementById("n").textContent=alerts.length+"건";
    const name={block:"차단",review:"확인",log:"기록"}, count=a=>alerts.filter(x=>x.action===a).length, ips=[...new Set(alerts.map(x=>x.block_ip).filter(Boolean))];
    document.getElementById("sum").textContent="차단 "+count("block")+"건 · 확인 "+count("review")+"건 · 기록 "+count("log")+"건 · 차단을 요청받은 IP "+ips.length+"개"+(ips.length?": "+ips.slice(-10).join(", "):"")+" (시험용이라 실제로 막지는 않음)";
    const age=last?Math.round(Date.now()/1000-last.at):null, good=last&&last.healthy&&age<=30;
    beat.className=good?"good":"bad";
    beat.textContent=!last?"생존 신호를 받은 적이 없음":(good?"감시 정상":"감시 이상")+" · 마지막 생존 신호 "+age+"초 전 · 로그가 들어온 지 "
      +Object.entries(last.last_event_age_sec||{}).map(([k,v])=>k+" "+v+"초").join(", ")+" · 룰이 돈 지 "+(last.last_rule_run_age_sec??"?")+"초 · 알림 전달을 확인한 지 "+(last.last_forward_age_sec??"?")+"초"
      +(last.alert_limit_hit?" · 룰이 알림 한도에 걸림 (빠진 알림이 있을 수 있음)":"");
    document.getElementById("rows").replaceChildren(...alerts.slice(-200).reverse().map(x=>{
      const tr=document.createElement("tr");
      [new Date(x.at*1000).toLocaleTimeString("ko-KR"),name[x.action],x.severity,x.rule,x.host,x.user,from(x),x.file||x.command||x.reason].forEach((v,i)=>{
        const td=document.createElement("td"); td.textContent=v??"-"; if(i===1)td.className=x.action||""; if(i===2)td.className=x.severity; if(i===7)td.className="what"; tr.append(td)});
      return tr}));
  }catch(e){beat.className="bad"; beat.textContent="윗단에 연결할 수 없음"}
  setTimeout(draw,2000);
}
draw();
</script></html>"""


class Handler(BaseHTTPRequestHandler):
    def reply(self, code: int, body: bytes = b"{}", kind: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self) -> None:
        global mode
        mode = self.path.rsplit("/", 1)[-1]
        print("모드:", mode, flush=True)
        self.reply(200)

    def do_GET(self) -> None:
        if self.path == "/":
            return self.reply(200, PAGE.encode(), "text/html")
        # 계속 쌓이므로 필요한 기간만 준다. 모두 주면 이틀 만에 5MB 가 되어 화면이 멈췄다 (실험 015)
        since = float(self.path.partition("since=")[2] or 0)
        lines = [x for x in STORE.read_text(encoding="utf-8").splitlines() if json.loads(x)["at"] >= since] if STORE.exists() else []
        self.reply(200, f"[{','.join(lines)}]".encode())

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if mode == "fail":
            return self.reply(503)
        with STORE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.time(), **body}, ensure_ascii=False) + "\n")
        if body["type"] == "alert":
            print(f"[{body['severity']}] {body['host']} {body['rule']} | {body['reason']}", flush=True)
        elif body["type"] == "web":
            print(f"[요청 찾음] {body['web']['how']} {body['web']['ips'][:5]} {body['rule']}", flush=True)
        elif not body["healthy"]:
            print("[감시 이상]", {k: v for k, v in body.items() if k not in ("type", "id")}, flush=True)
        if mode == "drop":
            self.close_connection = True
            return self.connection.close()
        self.reply(200)

    def log_message(self, *args: object) -> None:
        pass


ThreadingHTTPServer(("0.0.0.0", 8099), Handler).serve_forever()
