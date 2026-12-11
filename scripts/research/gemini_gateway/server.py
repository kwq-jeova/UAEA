"""One private loopback gateway per research session; only this process reads the key."""
import hmac
import http.client
import json
import os
import select
import socket
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .billing import Ledger, MODEL, RATE_CARD, Refused, SMOKE_BATCH
from .protocol import History, Stream, wire

API_HOST = "generativelanguage.googleapis.com"
API_PATH = f"/v1beta/models/{MODEL}:streamGenerateContent?alt=sse"


def settings(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise Refused("gemini.env requires owner-only mode 0600")
        config = {}
        for line in f:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            name, sep, value = line.strip().partition("=")
            if not sep or name in config or name not in ("GEMINI_API_KEY","ENTITLEMENT_DAY_UTC","HTTPS_PROXY"):
                raise Refused("Invalid gemini.env entry")
            config[name] = value.strip()
        key = config.get("GEMINI_API_KEY","")
        if not key or not key.isascii() or any(not (c.isalnum() or c in "-_") for c in key):
            raise Refused("Missing or invalid Gemini credential")
        return config


def frames(resp):
    data = []
    size = 0
    while True:
        line = resp.readline(1024*1024)
        if not line:
            if data:
                raise Refused("Unterminated native SSE frame")
            break
        if not line.endswith(b"\n"):
            raise Refused("Invalid native SSE line")
        line = line.rstrip(b"\r\n")
        if not line:
            if data:
                yield json.loads(b"\n".join(data))
            data, size = [], 0
        elif line.startswith(b"data:"):
            size += len(line)
            if size > 2*1024*1024:
                raise Refused("Native SSE frame too large")
            data.append(line[5:].lstrip())


def upstream(mock_port, proxy):
    if mock_port:
        return http.client.HTTPConnection("127.0.0.1", mock_port, timeout=20)
    if proxy:
        url=urlsplit(proxy)
        if url.scheme!="http" or not url.hostname or url.username or url.password or url.path not in ("","/") or url.query or url.fragment:
            raise Refused("Expected HTTP CONNECT proxy without embedded credentials")
        if url.port in (8001,8003):
            raise Refused("Reserved local service port")
        conn=http.client.HTTPSConnection(url.hostname,url.port or 80,timeout=20)
        conn.set_tunnel(API_HOST,443)
        return conn
    return http.client.HTTPSConnection(API_HOST,443,timeout=20)


def serve(session, ledger, batch, secret, key, *, mock_port=None, proxy=None, smoke=True):
    history=History(session/"native-parts.sqlite")
    single=threading.Lock()
    stopped=threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass

        def do_POST(self):
            if not hmac.compare_digest(self.headers.get("X-UAEA-Session",""),secret):
                self.send_error(403)
                return
            if self.path=="/cancel":
                stopped.set()
                self.send_response(204)
                self.end_headers()
                return
            compact=self.path=="/v1/responses/compact"
            if not compact and self.path!="/v1/responses":
                self.send_error(404)
                return
            if not single.acquire(False):
                self.send_error(409)
                return
            sent=False
            rid=None
            conn=None
            finished=threading.Event()
            aborted=threading.Event()
            deadline=time.monotonic()+900
            def monitor(sock):
                while not finished.wait(.1):
                    try:
                        readable=select.select([self.connection],[],[],0)[0]
                        disconnected=readable and not self.connection.recv(1,socket.MSG_PEEK)
                        if disconnected or stopped.is_set() or time.monotonic()>=deadline:
                            aborted.set()
                            sock.shutdown(socket.SHUT_RDWR)
                            return
                    except OSError:
                        return
            try:
                if stopped.is_set():
                    raise Refused("Session canceled")
                n=int(self.headers.get("Content-Length","0"))
                if not 0<n<=2*1024*1024 or self.headers.get("Transfer-Encoding"):
                    raise Refused("Invalid Responses request length")
                request=json.loads(self.rfile.read(n))
                native=history.native(request, 512 if smoke else 8192, compact)
                allowed={d["name"] for t in native.get("tools",[]) for d in t["functionDeclarations"]}
                policy = native.get("toolConfig", {}).get("functionCallingConfig", {})
                if policy.get("mode") == "NONE":
                    allowed.clear()
                elif policy.get("mode") == "ANY":
                    allowed.intersection_update(policy["allowedFunctionNames"])
                body=wire(native).encode()
                if mock_port is None and datetime.now(timezone.utc).date().isoformat() > "2026-12-31":
                    raise Refused("Pinned Gemini rates expired; review before dispatch")
                conn=upstream(mock_port,proxy)
                rid=ledger.reserve(batch,body,native["generationConfig"]["maxOutputTokens"],smoke=smoke)
                conn.connect()
                sock=conn.sock
                sock.settimeout(180)
                threading.Thread(target=monitor,args=(sock,),daemon=True).start()
                conn.request("POST",API_PATH,body,{"Content-Type":"application/json","Accept":"text/event-stream",
                                                 "x-goog-api-key":key})
                response=conn.getresponse()
                if response.status!=200 or response.headers.get_content_type()!="text/event-stream":
                    raise Refused(f"Native HTTP {response.status} or invalid content type")
                if not compact:
                    self.send_response(200)
                    self.send_header("Content-Type","text/event-stream")
                    self.end_headers()
                    sent=True
                def emit(event):
                    if not compact:
                        self.wfile.write(("data: "+wire(event)+"\n\n").encode())
                        self.wfile.flush()
                stream=Stream(emit,allowed,require_call=policy.get("mode") == "ANY")
                for frame in frames(response):
                    stream.chunk(frame)
                if stopped.is_set() or aborted.is_set() or response.length not in (None,0) or not stream.finish_reason:
                    raise Refused("Stream ended before native terminal")
                receipt=ledger.finish(rid,stream.usage)
                rid=None
                self.record(receipt,stream.rid)
                stream.finish(history)
                if compact:
                    if stream.finish_reason!="STOP" or not stream.text:
                        raise Refused("Incomplete compaction")
                    output=wire({"output":[history.compact(stream.text)]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type","application/json")
                    self.send_header("Content-Length",str(len(output)))
                    self.end_headers()
                    sent=True
                    self.wfile.write(output)
            except Exception as exc:
                # Neither remote error bodies, proxy credentials nor inbound headers enter logs.
                reason=str(exc) if isinstance(exc,Refused) else type(exc).__name__
                with (session/"gateway-errors.jsonl").open("a") as f:
                    f.write(wire({"path":self.path,"reason":reason})+"\n")
                if rid:
                    pending_rid, rid = rid, None
                    self.record(ledger.finish(pending_rid, None), None)
                if not sent:
                    try:
                        self.send_error(400,reason)
                    except OSError:
                        pass
            finally:
                finished.set()
                try:
                    if conn:
                        conn.close()
                    if rid:
                        self.record(ledger.finish(rid,None),None)
                finally:
                    single.release()
        def record(self,receipt,response):
            with (session/"gemini-billing-receipts.jsonl").open("a") as f:
                f.write(wire(dict(receipt,response=response,model=MODEL,rate_card=RATE_CARD))+"\n")
                f.flush()
                os.fsync(f.fileno())

    http=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    http.cancel_session=stopped.set
    return http


def main():
    os.umask(0o077)
    cfg=json.loads(sys.stdin.readline())
    from .session import live_root, verify_identity
    mock=cfg.get("mock_port")
    session=Path(cfg["session"])
    if mock is not None:
        if type(mock) is not int or not 1<=mock<=65535 or mock in (8001,8003):
            raise Refused("Invalid loopback fixture")
        verify_identity(session, mock=True)
        key,day,proxy="offline-fake",None,None
    else:
        verify_identity(session, mock=False)
        config=settings(Path.home()/".config/uaea/gemini.env")
        key=config["GEMINI_API_KEY"]
        day=int(config["ENTITLEMENT_DAY_UTC"]) if config.get("ENTITLEMENT_DAY_UTC") else None
        proxy=config.get("HTTPS_PROXY")
    root=session.parent if mock else live_root()
    ledger=Ledger(root/"billing.sqlite",day)
    server=serve(session,ledger,SMOKE_BATCH,cfg["secret"],key,mock_port=mock,proxy=proxy,smoke=mock is None or cfg.get("smoke_fixture",False))
    with server:
        def parent_gone():
            sys.stdin.read()
            server.cancel_session()
            server.shutdown()
        threading.Thread(target=parent_gone,daemon=True).start()
        print(server.server_port,flush=True)
        server.serve_forever()


if __name__=="__main__":
    main()
