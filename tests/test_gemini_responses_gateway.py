"""CPU only: the upstream is an HTTP fixture; no credentials or Google connectivity."""
import http.client
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/"scripts"),str(ROOT/"runtime/phase1-runtime")]
from research.gemini_gateway import billing, protocol, session, server

USAGE=dict(promptTokenCount=100,cachedContentTokenCount=20,candidatesTokenCount=5,thoughtsTokenCount=3,totalTokenCount=108)


def frames(parts,reason="STOP",usage=USAGE):
    rows=[{"candidates":[{"content":{"role":"model","parts":[p]}}]} for p in parts]
    rows.append({"candidates":[{"finishReason":reason}]})
    if usage is not None:
        rows[-1]["usageMetadata"]=usage
    return rows


def strict_google_request(body):
    """Independent oracle for the native text/function subset exercised by this fixture."""
    def require(ok, why):
        if not ok:
            raise ValueError(why)

    def fields(obj, allowed, required=()):
        require(isinstance(obj, dict) and set(required) <= obj.keys() <= set(allowed),
                f"unexpected or missing field (expected {allowed})")

    def schema(node, *, legacy):
        common = {"type", "description", "properties", "required", "items", "enum", "minimum", "maximum"}
        fields(node, common | ({"nullable"} if legacy else {"additionalProperties"}), ["type"])
        typ = node["type"]
        if legacy:
            require(isinstance(typ, str), "legacy Schema.type must be scalar")
        types = typ if isinstance(typ, list) else [typ]
        vocabulary = {"object", "array", "integer", "number", "string", "boolean", "null"}
        require(types and all(isinstance(t, str) and t.lower() in vocabulary for t in types), "invalid type")
        props = node.get("properties", {})
        require(isinstance(props, dict), "properties must be an object")
        for child in props.values():
            schema(child, legacy=legacy)
        if "items" in node:
            schema(node["items"], legacy=legacy)
        if "required" in node:
            required = node["required"]
            require(isinstance(required, list) and all(isinstance(k,str) and k in props for k in required),
                    "invalid required properties")
        if "additionalProperties" in node and not isinstance(node["additionalProperties"], bool):
            schema(node["additionalProperties"], legacy=False)

    fields(body, {"contents","systemInstruction","generationConfig","tools","toolConfig"}, ["contents"])
    if "systemInstruction" in body:
        instruction = body["systemInstruction"]
        fields(instruction, {"parts"}, ["parts"])
        for part in instruction["parts"]:
            fields(part, {"text"}, ["text"])
            require(isinstance(part["text"], str), "instruction must be text")
    gen = body.get("generationConfig", {})
    fields(gen, {"maxOutputTokens","thinkingConfig"})
    if "thinkingConfig" in gen:
        fields(gen["thinkingConfig"], {"includeThoughts","thinkingLevel"})
    names = set()
    for tool in body.get("tools", []):
        fields(tool, {"functionDeclarations"}, ["functionDeclarations"])
        for decl in tool["functionDeclarations"]:
            fields(decl, {"name","description","parameters","parametersJsonSchema"}, ["name"])
            require(isinstance(decl["name"], str) and decl["name"] not in names, "duplicate or invalid name")
            names.add(decl["name"])
            keys = {"parameters","parametersJsonSchema"}.intersection(decl)
            require(len(keys) <= 1, "mutually exclusive parameter fields")
            for key in keys:
                schema(decl[key], legacy=(key=="parameters"))
    if "toolConfig" in body:
        fields(body["toolConfig"], {"functionCallingConfig"}, ["functionCallingConfig"])
        cfg = body["toolConfig"]["functionCallingConfig"]
        fields(cfg, {"mode","allowedFunctionNames"}, ["mode"])
        require(cfg["mode"] in ("AUTO","NONE","ANY"), "unexpected mode")
        if "allowedFunctionNames" in cfg:
            selected = cfg["allowedFunctionNames"]
            require(cfg["mode"]=="ANY" and isinstance(selected,list) and selected
                    and all(isinstance(n,str) and n in names for n in selected), "invalid allowedFunctionNames")

    previous = None
    pending = []
    require(isinstance(body["contents"],list) and body["contents"], "missing contents")
    for turn in body["contents"]:
        fields(turn, {"role","parts"}, ["role","parts"])
        role, parts = turn["role"], turn["parts"]
        require(role in ("user","model") and role != previous, "invalid or non-alternating role")
        require(isinstance(parts,list) and parts, "missing parts")
        count = len(pending)
        require(len(parts) >= count and (not pending or role=="user"), "missing adjacent response turn")
        calls = []
        for i, part in enumerate(parts):
            fields(part, {"text","thought","thoughtSignature","functionCall","functionResponse"})
            kinds = {"text","functionCall","functionResponse"}.intersection(part)
            require(len(kinds)==1 or (not kinds and part.get("thoughtSignature")), "invalid Part data")
            if i < count:
                require("functionResponse" in part, "function responses must precede projected text")
                result = part["functionResponse"]
                fields(result, {"id","name","response"}, ["name","response"])
                require((result["name"],result.get("id")) == pending[i], "wrong function response order or identity")
                require(isinstance(result["response"],dict), "functionResponse.response must be a Struct")
            else:
                require("functionResponse" not in part, "orphan function response")
            if "functionCall" in part:
                call = part["functionCall"]
                fields(call, {"id","name","args"}, ["name"])
                require(role=="model" and isinstance(call.get("args",{}),dict), "invalid functionCall")
                require(calls or part.get("thoughtSignature"), "first functionCall missing signature")
                calls.append((call["name"],call.get("id")))
            if "text" in part:
                require(isinstance(part["text"],str), "non-text Part")
        previous, pending = role, calls
    require(not pending, "missing function response turn")


@contextmanager
def google(replies):
    calls=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_POST(self):
            idx=len(calls)
            calls.append((self.path, self.headers.get("x-goog-api-key"),
                          json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            try:
                strict_google_request(calls[-1][2])
            except (ValueError, TypeError) as exc:
                raw = json.dumps({"error":{"code":400,"status":"INVALID_ARGUMENT","message":str(exc)}}).encode()
                self.send_response(400)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if idx>=len(replies):
                self.send_error(409)
                return
            self.send_response(200)
            self.send_header("Content-Type","text/event-stream")
            self.end_headers()
            try:
                stream=replies[idx]
                for row in (stream() if callable(stream) else stream):
                    self.wfile.write(("data: "+json.dumps(row)+"\n\n").encode()); self.wfile.flush()
            except (ConnectionResetError,BrokenPipeError):
                pass
    http=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    thread=threading.Thread(target=http.serve_forever,daemon=True)
    thread.start()
    try:
        yield http.server_port,calls
    finally:
        http.shutdown();http.server_close();thread.join()


class Offline(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix="uaea-gemini-offline-")
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.path=session.new_session(self.root,"fixture",mock=True)

    def test_budget_restart_and_unknown(self):
        db=self.root/"billing.sqlite"
        ledger=billing.Ledger(db)
        first=ledger.reserve("pair",b"x",512,smoke=True)
        self.assertEqual(ledger.finish(first,None)["state"],"pending")
        second=billing.Ledger(db).reserve("pair",b"x",512,smoke=True)
        with self.assertRaises(billing.Refused):
            billing.Ledger(db).reserve("pair",b"x",512,smoke=True)
        self.assertEqual(ledger.finish(second,USAGE)["charge_nano_usd"],91500)
        with self.assertRaises(billing.Refused):
            ledger.reserve("costly",b"x"*70000,512,smoke=True)
        with self.assertRaises(billing.Refused):
            billing.Ledger(db,day=5)

    def test_rolling_and_anniversary(self):
        db=self.root/"month"
        now=[2_000_000_000]
        l=billing.Ledger(db,clock=lambda:now[0])
        rid=l.reserve("a",b"",512,smoke=False)
        with l.transaction() as con:
            con.execute("UPDATE attempts SET reserve=? WHERE id=?",(billing.MONTH_CAP,rid))
        now[0]+=32*86400
        with self.assertRaises(billing.Refused):
            l.reserve("b",b"",512,smoke=False)
        l.finish(rid,USAGE)
        with l.transaction() as con:
            self.assertEqual(l.exposure(con,now[0]),91500)
            self.assertEqual(l.exposure(con,now[0]+32*86400),0)
        feb=datetime(2026,2,28,tzinfo=timezone.utc)
        self.assertEqual(billing.window_start(feb.timestamp(),31),feb.timestamp())

    def test_session_isolation(self):
        for name in ("step1a_s11","../daily","real-user","/tmp/external"):
            with self.subTest(name=name),self.assertRaises((billing.Refused,FileExistsError)):
                session.new_session(self.root,name,mock=True)
        with self.assertRaises(billing.Refused):
            session.checked_session(self.path,mock=False)
        with self.assertRaises(FileExistsError):
            session.new_session(self.root,"fixture",mock=True)

    def test_reject_foreign_tool_history(self):
        h=protocol.History(self.path/"p.sqlite")
        item=dict(type="function_call",name="read_section",call_id="foreign",arguments="{}")
        with self.assertRaises(billing.Refused):
            h.native(dict(model=billing.MODEL,input=[item]),512)
        with self.assertRaises(billing.Refused):
            h.native(dict(model=billing.MODEL,input=[dict(type="function_call_output",call_id="foreign",output="ok")]),512)

    def test_secret_permissions(self):
        p=self.root/"sample.env"
        p.write_text("GEMINI_API_KEY=not-a-real-key\n")
        p.chmod(0o644)
        with self.assertRaises(billing.Refused):server.settings(p)
        p.chmod(0o600)
        self.assertEqual(server.settings(p)["GEMINI_API_KEY"],"not-a-real-key")
        link=self.root/"link"
        link.symlink_to(p)
        with self.assertRaises(OSError):server.settings(link)

    @contextmanager
    def real(self,replies, *, smoke_fixture=False):
        from research.daily.daily_paths import HARNESS
        binary=Path(os.getenv("UAEA_HARNESS_BIN") or HARNESS or "/missing")
        if not binary.is_file():
            self.skipTest("Installed Harness 0.170 required")
        from unittest.mock import patch
        with (patch.dict(os.environ, GEMINI_API_KEY="sentinel-gemini", GOOGLE_API_KEY="sentinel-google"),
              google(replies) as (mock,calls),
              session.gateway(self.path,mock,smoke_fixture=smoke_fixture) as (port,token)):
            with session.harness(self.path,port,token,binary) as app:
                env=Path(f"/proc/{app.process.pid}/environ").read_bytes().split(b"\0")
                self.assertFalse(any(x.startswith((b"GEMINI_API_KEY=",b"GOOGLE_API_KEY=")) for x in env))
                yield app,calls,port,token

    def test_native_plain_thought_and_missing_usage(self):
        with self.real([frames([{"thought":True,"text":"considering"},{"text":"fixture ok"}],usage=None)]) as (app,calls,_,__):
            result=session.turn(app,self.path,"Say fixture ok.")
            self.assertTrue(result["delivery_complete"],(result, self.errors()))
            self.assertEqual(result["answers"][-1],"fixture ok")
            self.assertEqual(len(calls),1)
            self.assertEqual({d["name"] for d in calls[0][2]["tools"][0]["functionDeclarations"]},protocol.ALLOWED)
            declarations = {d["name"]: d for d in calls[0][2]["tools"][0]["functionDeclarations"]}
            archived = json.loads((ROOT/"scripts/research/daily/actual-prior-tool-definition.json").read_text())
            self.assertEqual(declarations["goal_hypothesis"]["parametersJsonSchema"], archived["parameters"])
            self.assertTrue(all("parameters" not in d for d in declarations.values()))
            ordinal = declarations["read_section"]["parametersJsonSchema"]
            self.assertIs(ordinal["additionalProperties"], False)
            self.assertEqual(ordinal["properties"]["section_index"], {"type":"integer","minimum":1})
            self.assertEqual(calls[0][:2],(server.API_PATH,"offline-fake"))
            self.assertEqual(self.receipts()[-1]["state"],"pending")
            raw=next((self.path/"streams").glob("*/upstream.sse")).read_text()
            self.assertIn("response.reasoning_summary_text.delta",raw)
            for name in ("model-http-audit.jsonl","app-server-events.jsonl","codex-home/config.toml","stderr.log"):
                contents=(self.path/name).read_text()
                self.assertFalse(any(key in contents for key in ("sentinel-gemini","sentinel-google","offline-fake")))

    def errors(self):
        return session.rows(self.path/"gateway-errors.jsonl")

    def receipts(self):
        return session.rows(self.path/"gemini-billing-receipts.jsonl")

    def test_native_parallel_and_signed_replay(self):
        parts=[{"thought":True,"text":"look"},
               {"functionCall":{"name":"read_section","args":{"path":"README.md","section_index":1}},"thoughtSignature":"first-signature"},
               {"functionCall":{"name":"read_section","args":{"path":"README.md","section_index":1}}},
               {"text":"","thoughtSignature":"tail-signature"}]
        with self.real([frames(parts),frames([{"text":"read twice"}])]) as (app,calls,_,__):
            r=session.turn(app,self.path,"Read section 1 of README.md twice, then report.")
            self.assertTrue(r["delivery_complete"],(r,self.errors()))
            self.assertEqual(len(calls),2)
            self.assert_bridge_tail(calls,2)
            contents=calls[-1][2]["contents"]
            idx=next(i for i,c in enumerate(contents) if c["parts"]==parts)
            outputs=contents[idx+1]["parts"][:2]
            self.assertEqual([x["functionResponse"]["name"] for x in outputs],["read_section"]*2)
            self.assertTrue(all("deterministic H3" in str(x) for x in outputs),str(outputs)[:1000])
            native=[r["message"] for r in session.rows(app.events_path) if "message" in r]
            self.assertEqual(len({m["params"]["callId"] for m in native if m.get("method")=="item/tool/call"}),2)

    def test_native_truncation(self):
        with self.real([frames([{"text":"unfinished half"}],"MAX_TOKENS")]) as (app,calls,_,__):
            r=session.turn(app,self.path,"Return a sentence.")
            self.assertFalse(r["delivery_complete"])
            self.assertEqual(len(calls),1)
            raw=next((self.path/"streams").glob("*/upstream.sse")).read_text()
            self.assertEqual(r["partial_answers"],["unfinished half"])
            self.assertEqual(r["upstream_incomplete_reason"],"max_output_tokens")
            self.assertIn("unfinished half",raw);self.assertIn("max_output_tokens",raw)

    def test_native_compaction_and_followup(self):
        from research.longitudinal_dialogue import compact_existing_thread
        text=lambda t:frames([{"text":t}])
        with self.real([text("alpha"),text("handoff alpha"),text("after alpha")]) as (app,calls,_,__):
            self.assertTrue(session.turn(app,self.path,"Say alpha.")["delivery_complete"])
            compact_existing_thread(app,self.path,1)
            result=session.turn(app,self.path,"Continue.")
            self.assertTrue(result["delivery_complete"],(result,self.errors()))
            paths=[r["path"] for r in session.rows(self.path/"model-http-audit.jsonl") if r["event"]=="request_prepared"]
            self.assertEqual(paths,["/v1/responses"]*3)  # Actual 0.170 custom-provider compact route
            self.assertEqual(len(calls),3)
            self.assertIn("handoff alpha",str(calls[-1][2]["contents"]))

    def test_native_cancel(self):
        stop=threading.Event()
        def slow():
            yield {"candidates":[{"content":{"parts":[{"text":"started"}]}}]}
            stop.wait(6)
        try:
            with self.real([slow]) as (app,calls,port,token):
                def interrupt():
                    for _ in range(200):
                        if calls and app._turn_wait and app._turn_wait.get("turn_id"): break
                        time.sleep(.02)
                    # Cancel the actual active Native Turn, then terminate the converter's upstream read.
                    session.cancel(port,token)
                    if app._turn_wait and app._turn_wait.get("turn_id"):
                        app._send({"jsonrpc":"2.0","id":app._next_id(),"method":"turn/interrupt",
                                   "params":{"threadId":app.thread_id,"turnId":app._turn_wait["turn_id"]}})
                th=threading.Thread(target=interrupt)
                th.start()
                try:
                    result=session.turn(app,self.path,"Wait for text.")
                finally:
                    th.join()
                self.assertFalse(result["delivery_complete"])
                self.assertEqual(len(calls),1)
                self.assertEqual(self.receipts()[-1]["state"],"pending")
        finally:
            stop.set()

    def test_gateway_restart_restores_signed_group_and_two_send_lock(self):
        parts=[{"functionCall":{"id":"native1","name":"read_section","args":{"section_index":1}},
                "thoughtSignature":"mock-first"},
               {"functionCall":{"id":"native2","name":"read_section","args":{"section_index":2}}},
               {"text":"","thoughtSignature":"mock-trailer"}]
        request={"model":billing.MODEL,"input":[{"role":"user","content":"read both"}],
                 "tools":[{"type":"function","name":"read_section","parameters":{"type":"object"}}]}
        with google([frames(parts),frames([{"text":"ok"}],usage=None)]) as (mock,calls):
            with session.gateway(self.path,mock,smoke_fixture=True) as address:
                status,raw=self.post(address,request)
                self.assertEqual(status,200)
                events=[json.loads(l[6:]) for l in raw.splitlines() if l.startswith(b"data: ")]
                issued=[r["item"] for r in events if r["type"]=="response.output_item.done"]
                self.assertEqual(len(issued),2)
            # Deliberately reverse the Host receipt arrival order. Replay original FC order.
            for item in issued:
                request["input"].append(item)
            for i in (1,0):
                request["input"].append({"type":"function_call_output","call_id":issued[i]["call_id"],"output":str(i)})
            with session.gateway(self.path,mock,smoke_fixture=True) as address:
                self.assertEqual(self.post(address,request)[0],200)
            self.assertEqual(calls[1][2]["contents"][-2]["parts"],parts)
            replies=[p["functionResponse"] for p in calls[1][2]["contents"][-1]["parts"]]
            self.assertEqual([(r["id"],r["response"]["output"]) for r in replies],[("native1","0"),("native2","1")])
            with session.gateway(self.path,mock,smoke_fixture=True) as address:
                self.assertEqual(self.post(address,request)[0],400)
            self.assertEqual(len(calls),2)
            self.assertEqual([r["state"] for r in self.receipts()],["settled","pending"])

    def post(self,address,body,path="/v1/responses"):
        port,token=address
        conn=http.client.HTTPConnection("127.0.0.1",port,timeout=8)
        try:
            conn.request("POST",path,json.dumps(body),{"X-UAEA-Session":token})
            reply=conn.getresponse()
            return reply.status,reply.read()
        finally:
            conn.close()

    def test_compact_http_contract_and_scoped_reference(self):
        request={"model":billing.MODEL,"input":[{"role":"user","content":"remember alpha"}]}
        with google([frames([{"text":"alpha summary"}]),frames([{"text":"continued"}])]) as (mock,calls):
            with session.gateway(self.path,mock) as address:
                status,raw=self.post(address,request,"/v1/responses/compact")
                self.assertEqual(status,200)
                compact=json.loads(raw)["output"][0]
            with session.gateway(self.path,mock) as address:
                request["input"]=[compact,{"role":"user","content":"continue"}]
                self.assertEqual(self.post(address,request)[0],200)
                self.assertIn("alpha summary",str(calls[-1][2]["contents"]))
                compact["encrypted_content"]="foreign-ref"
                self.assertEqual(self.post(address,request)[0],400)
                self.assertEqual(len(calls),2)

    def test_concurrent_batch_and_money_boundary(self):
        from concurrent.futures import ThreadPoolExecutor
        ledger=billing.Ledger(self.root/"race.sqlite")
        def reserve(_):
            try:
                return ledger.reserve("same-batch",b"a",512,smoke=True)
            except billing.Refused:
                return None
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(bool(v) for v in pool.map(reserve,range(8))),2)
        with ledger.transaction() as db:
            db.execute("UPDATE attempts SET reserve=0")
            db.execute("UPDATE attempts SET reserve=? WHERE rowid=1",
                       (billing.MONTH_CAP-((1024+1)*billing.INPUT+billing.OUTPUT),))
        ledger.reserve("on-the-line",b"a",1,smoke=False)
        with self.assertRaises(billing.Refused):
            ledger.reserve("above",b"a",1,smoke=False)

    def test_no_retry_on_google_failure(self):
        with self.real([]) as (app,calls,_,__):
            r=session.turn(app,self.path,"One attempt.")
            self.assertFalse(r["delivery_complete"])
            self.assertEqual(len(calls),1)
            self.assertEqual(self.receipts()[0]["state"],"pending")

    def test_two_request_smoke_envelope_on_real_harness(self):
        import re
        fc={"functionCall":{"name":"read_section","args":{"path":"sample.md","section_index":1}},
            "thoughtSignature":"offline-signature"}
        def echo_read():
            found=re.search(r"sample-[0-9a-f]{12}",str(calls[-1][2]["contents"]))
            return frames([{"text":found.group() if found else "no verified marker"}])
        with self.real([frames([fc]),echo_read],smoke_fixture=True) as (app,calls,_,__):
            result,check=session.smoke_turn(app,self.path)
            self.assert_bridge_tail(calls,1)
            self.assertTrue(all(check.values()),(result,check,self.errors()))
            prebooked=sum(r["reserved_nano_usd"] for r in self.receipts())
            self.assertLessEqual(prebooked,billing.SMOKE_CAP)
            print(f"Offline two-request dispatch estimate: ${prebooked/billing.USD:.6f}")

    def test_no_partial_tool_dispatch_on_truncation(self):
        fc={"functionCall":{"name":"read_section","args":{"path":"README.md","section_index":1}},
            "thoughtSignature":"mock-signature"}
        with self.real([frames([fc],"MAX_TOKENS")]) as (app,calls,_,__):
            self.assertFalse(session.turn(app,self.path,"Read a section.")["delivery_complete"])
            self.assertEqual(len(calls),1)
            self.assertFalse(any(r.get("message",{}).get("method")=="item/tool/call"
                                 for r in session.rows(app.events_path)))

    def test_preterminal_usage_does_not_release_hold(self):
        replies=[{"candidates":[{"content":{"parts":[{"text":"partial"}]}}],"usageMetadata":USAGE}]
        request={"model":billing.MODEL,"input":"hello"}
        with google([replies]) as (mock,calls),session.gateway(self.path,mock) as address:
            status,raw=self.post(address,request)
            self.assertEqual(status,200)
            self.assertNotIn(b"response.completed",raw)
            self.assertEqual(self.receipts()[0]["state"],"pending")
            self.assertEqual(len(calls),1)

    def test_default_launcher_dispatch(self):
        import subprocess
        launcher=ROOT/"scripts/research/daily/start_runtime.sh"
        env=dict(os.environ,UAEA_RUNTIME_BASE=str(self.root/"unused-daily"))
        def dry(args):
            return subprocess.check_output(["bash",str(launcher),*args],text=True,env=env)
        self.assertEqual(dry(["probe","--dry-run"]),dry(["--provider","local-bolt","probe","--dry-run"]))
        self.assertIn("--paid-smoke",dry(["--provider","gemini","--help"]))
        self.assertFalse((self.root/"unused-daily").exists())

    def test_abrupt_process_exit_keeps_inflight_reservation(self):
        import subprocess
        db=self.root/"crash.sqlite"
        child=("from pathlib import Path\nfrom research.gemini_gateway.billing import Ledger\n"
               "import os,sys\nl=Ledger(Path(sys.argv[1]))\n"
               "l.reserve('smoke',b'x'*43000,512,smoke=True)\nos._exit(19)")
        proc=subprocess.run([sys.executable,"-B","-c",child,str(db)],
                            env=dict(os.environ,PYTHONPATH=str(ROOT/"scripts")))
        self.assertEqual(proc.returncode,19)
        reopened=billing.Ledger(db)
        with self.assertRaises(billing.Refused):
            reopened.reserve("smoke",b"x"*43000,512,smoke=True)
        with reopened.transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM attempts").fetchall(),[("inflight",)])

    def test_signed_text_and_partial_argument_refusal(self):
        h=protocol.History(self.path/"history.sqlite")
        stream=protocol.Stream(lambda event: None,protocol.ALLOWED)
        original=[{"text":"seen","thoughtSignature":"text-sig"},{"text":"","thoughtSignature":"empty-sig"}]
        for row in frames(original):
            stream.chunk(row)
        stream.finish(h)
        req={"model":billing.MODEL,"input":[{"role":"user","content":"first"},*stream.items,
                                            {"role":"user","content":"second"}]}
        self.assertEqual(h.native(req,512)["contents"][1]["parts"],original)
        broken=protocol.Stream(lambda event: None,protocol.ALLOWED)
        with self.assertRaises(billing.Refused):
            broken.chunk(frames([{"functionCall":{"name":"read_section","willContinue":True},
                                  "thoughtSignature":"sig"}])[0])

    def assert_bridge_tail(self, calls, count):
        from harness.request_audit import redact
        request = [r["request"] for r in session.rows(self.path/"model-http-audit.jsonl")
                   if r["event"] == "request_prepared"][-1]
        source = [item for item in request["input"] if item.get("type") != "reasoning"]
        after = max(i for i,item in enumerate(source) if item.get("type")=="function_call_output") + 1
        native = calls[-1][2]
        contents = native["contents"]
        self.assertEqual([c["role"] for c in contents], ["user","model","user"])
        parts = contents[-1]["parts"]
        self.assertEqual([set(p) for p in parts[:count]], [{"functionResponse"}]*count)
        self.assertEqual(len(parts)-count, len(source)-after)
        tags = set()
        system = native["systemInstruction"]["parts"][0]["text"]
        for i,item in enumerate(source[after:], after):
            part = parts[count+i-after]
            text = protocol.message_text(item)
            tag = text.split(">",1)[0]+">"
            tags.add(tag)
            if item["role"] == "developer":
                self.assertEqual(part, {"text":f"[developer item {i}]"})
                self.assertIn(f"[developer item {i}]\n{tag}", system)
            else:
                self.assertEqual(item["role"],"user")
                self.assertEqual(redact(part["text"]),text)
        self.assertTrue({"<uaea.semantic_state_projection>", "<external_uaea.current_user_request>",
                         "<external_uaea.goal_hypotheses>"} <= tags)

    def test_receipt_struct_and_host_value_preservation(self):
        from copy import deepcopy
        history = protocol.History(self.path/"receipts.sqlite")
        item = {"type":"function_call","name":"read_section","call_id":"c1","arguments":"{}"}
        history.save("r1", [{"functionCall":{"name":"read_section","args":{}},"thoughtSignature":"sig"}], [item])
        for raw, expected in [
                ('{"ok":false,"reason":"denied"}', {"ok":False,"reason":"denied"}),
                ({"ok":True},{"ok":True}), ("unsupported call: web_search",{"output":"unsupported call: web_search"}),
                ("Budget closeout: no new operation executed.",{"output":"Budget closeout: no new operation executed."}),
                ("",{"output":""}), ("{bad",{"output":"{bad"}), ("[1,2]",{"output":"[1,2]"}),
                ([1,2],{"output":[1,2]}), (0,{"output":0}), ("0",{"output":"0"}), (None,{"output":None})]:
            with self.subTest(raw=raw):
                q = {"model":billing.MODEL,"input":[{"role":"user","content":"read"},item,
                     {"type":"function_call_output","call_id":"c1","output":raw}]}
                original = deepcopy(q)
                native = history.native(q,512)
                strict_google_request(native)
                self.assertEqual(native["contents"][-1]["parts"][0]["functionResponse"]["response"],expected)
                self.assertEqual(q,original)

    def test_choices_on_native_http_and_local_fields(self):
        tools = [{"type":"function","name":n,"parameters":{"type":"object"}} for n in sorted(protocol.ALLOWED)]
        choices = [("auto",{"mode":"AUTO"}), ("none",{"mode":"NONE"}),
                   ({"type":"function","name":"read_section"},{"mode":"ANY","allowedFunctionNames":["read_section"]})]
        request = {"model":billing.MODEL,"input":"go","tools":tools,
                   "chat_template_kwargs":{"enable_thinking":False}, "stop":["</tool_call>"],"bolt_only":True}
        fc = {"functionCall":{"name":"read_section","args":{}},"thoughtSignature":"sig"}
        with google([frames([{"text":"ok"}]),frames([{"text":"ok"}]),frames([fc])]) as (mock,calls):
            with session.gateway(self.path,mock) as address:
                for choice,expected in choices:
                    status,raw = self.post(address,{**request,"tool_choice":choice})
                    self.assertEqual(status,200)
                    self.assertIn(b"response.completed",raw)
                    body = calls[-1][2]
                    self.assertEqual(body["toolConfig"]["functionCallingConfig"],expected)
                    self.assertEqual(set(body),{"contents","tools","toolConfig","generationConfig"})
                blocked = {"type":"function","name":"web_search"}
                self.assertEqual(self.post(address,{**request,"tool_choice":blocked})[0],400)
                self.assertEqual(len(calls),3)

    def test_policy_violation_cannot_dispatch_calls(self):
        names = ["read_section","goal_hypothesis"]
        tools = [{"type":"function","name":n,"parameters":{"type":"object"}} for n in names]
        call = {"functionCall":{"name":"goal_hypothesis","args":{}},"thoughtSignature":"sig"}
        forced = {"type":"function","name":"read_section"}
        with google([frames([call]),frames([call]),frames([{"text":"no call"}])]) as (mock,calls):
            with session.gateway(self.path,mock) as address:
                for choice in ("none",forced,forced):
                    _,raw=self.post(address,{"model":billing.MODEL,"input":"go","tools":tools,"tool_choice":choice})
                    self.assertNotIn(b"response.completed",raw)
                    self.assertNotIn(b'"type":"function_call"',raw)
                self.assertEqual(len(calls),3)

    def test_strict_upstream_returns_invalid_argument(self):
        from copy import deepcopy
        base = {"contents":[{"role":"user","parts":[{"text":"go"}]}]}
        legacy = {"type":"OBJECT","properties":{"id":{"type":"STRING","nullable":True}}}
        def decl(**params):
            return {**base,"tools":[{"functionDeclarations":[{"name":"f",**params}]}]}
        def nested(child):
            return {"type":"OBJECT","properties":{"nested":{"type":"ARRAY","items":child}}}
        good = decl(parameters=legacy)
        group = {"role":"model","parts":[{"functionCall":{"name":"f","id":"1"},"thoughtSignature":"sig"},
                                          {"functionCall":{"name":"f","id":"2"}}]}
        replies = [{"functionResponse":{"id":n,"name":"f","response":{"output":"ok"}}} for n in ("1","2")]
        def history(parts):
            return {"contents":base["contents"]+[group,{"role":"user","parts":parts}]}
        invalid = [
            {**base,"chat_template_kwargs":{}}, {**base,"generationConfig":{"stop":[]}},
            {"contents":[{"role":"system","parts":[{"text":"bad"}]}]},
            {"contents":[{"role":"developer","parts":[{"text":"bad"}]}]},
            decl(parameters=legacy,parametersJsonSchema={"type":"object"}),
            decl(parameters=nested({"type":["string","null"]})),
            decl(parameters=nested({"type":"OBJECT","additionalProperties":False})),
            history(list(reversed(replies))), history([replies[0],{"text":"interposed"},replies[1]]),
            history(replies[:1]), {**good,"toolConfig":{"functionCallingConfig":{"mode":"AUTO","allowedFunctionNames":["f"]}}},
        ]
        for val in ("Budget closeout", 1, [], None):
            bad=deepcopy(replies)
            bad[0]["functionResponse"]["response"]=val
            invalid.append(history(bad))
        unsigned=deepcopy(history(replies))
        del unsigned["contents"][1]["parts"][0]["thoughtSignature"]
        invalid.append(unsigned)
        with google([frames([{"text":"ok"}])]) as (port,_):
            self.assertEqual(self.post((port,"fake"),good,path=server.API_PATH)[0],200)
            for n,body in enumerate(invalid):
                with self.subTest(case=n):
                    status,raw=self.post((port,"fake"),body,path=server.API_PATH)
                    self.assertEqual(status,400)
                    self.assertEqual(json.loads(raw)["error"]["status"],"INVALID_ARGUMENT")

    def test_harness_named_call_then_answer_only(self):
        from unittest.mock import patch

        fc = {"functionCall":{"name":"read_section","args":{"path":"README.md","section_index":1}},
              "thoughtSignature":"fixture-first"}
        with self.real([frames([fc]),frames([{"text":"section received"}])]) as (app,calls,_,__):
            bridge = app._history_bridge
            restore = bridge.restore_runtime_context
            policies = iter([{"type":"function","name":"read_section"},"none"])
            def fixture_policy(request, *, compact=False):
                outgoing, decisions = restore(request, compact=compact)
                return {**outgoing, "tool_choice":next(policies), "chat_template_kwargs":{"enable_thinking":False}}, decisions

            with patch.object(bridge,"restore_runtime_context",side_effect=fixture_policy):
                result = session.turn(app,self.path,"Read section one and report.")
            self.assertTrue(result["delivery_complete"],(result,self.errors()))
            self.assertEqual([q["toolConfig"]["functionCallingConfig"] for _,_,q in calls],
                             [{"mode":"ANY","allowedFunctionNames":["read_section"]},{"mode":"NONE"}])
            self.assertTrue(all("chat_template_kwargs" not in q for _,_,q in calls))
            self.assert_bridge_tail(calls,1)
