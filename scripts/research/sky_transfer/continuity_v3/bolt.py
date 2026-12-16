"""Run on N1X with its already guarded B1 service. Never start or stop that service."""
from pathlib import Path
import os
import subprocess
import sys
from unittest.mock import patch
from trajectory import ROOT, PAIRS, schedule, stream, fingerprint
from analyze_growth import LOCK, reconstruct
from checkpoints import probes, compare
from live import store
from receipt import verify, require, digest
from experiment import HEAD, read
from rtx import check_baseline


def connect(out):
    os.environ.update(UAEA_RUNTIME_BASE=str(out), UAEA_DAILY_ADAPTER="bolt-74b",
                      UAEA_LAUNCH_BUNDLE="bolt-64k-b1-launch", UAEA_WEB_ENV_FILE=str(out/"unused.web.env"))
    os.environ.pop("SERPAPI_KEY",None)
    sys.path[:0] = [str(ROOT.parent/"daily"),str(ROOT.parents[1])]
    import pilot
    cfg = pilot.launch_config()
    require(pilot.B==out and pilot.ADAPTER=="bolt-74b" and cfg["context"]==65536
            and cfg["fixed_kv_bytes"]==8589934592 and cfg["model"]=="nemotron-bolt-n1x","B1 config")
    return pilot,pilot.auto_guard()


def send(pilot,guard,out,name,task):
    message,context = task
    folder = out/name
    folder.mkdir()
    (folder/"message").write_text(message,encoding="utf8")
    (folder/"context").write_text(context,encoding="utf8")
    capture = pilot.study.Capture
    original = capture.synchronized_projection

    def project(self,request,compact=False):
        q,detail = original(self,request,compact=compact)
        if not compact:
            block = dict(role="developer",content=[dict(type="input_text",text=context)])
            q = dict(q,input=[*q["input"],block])
        return q,detail

    argv = ["--guard",str(guard),"--profile",name,"--rehearsal","--input-file",str(folder/"message"),
            "--goal-projection-mode","shadow_capture"]
    with patch.object(capture,"synchronized_projection",project):
        require(pilot.main(argv) in (None,0),"guarded turn failed")


def main(mode,out,source=None):
    require(mode in ("run","audit") and sys.flags.dont_write_bytecode and not sys.flags.optimize,"mode")
    require(not out.is_relative_to(Path.cwd()) and "real-user" not in out.parts,"path")
    os.umask(0o077)
    check_baseline(HEAD)
    require(fingerprint([schedule(),PAIRS])==LOCK,"plan")
    rows = []
    lock = dict(commit=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),
                plan=LOCK,script=digest(Path(__file__).read_bytes()))
    if source is None:
        tasks = stream(rows)
    else:
        parent = read(source)
        require(parent["rows"][0]["model"]=="nemotron-bolt-n1x","must be Bolt history")
        checks = probes(parent)
        lock.update(source=fingerprint(parent),plan=fingerprint(checks))
        tasks = [x[-1] for x in checks]
    writing = mode=="run"
    if writing:
        require(not out.exists(),"fresh path")
        pilot,guard = connect(out)
        out.mkdir(parents=True)
    store(out/"lock.json",lock,writing)
    for i,task in enumerate(tasks):
        name=f"r{i:02}"
        if writing:
            send(pilot,guard,out,name,task)
        turn, = (out/"rehearsal-profiles"/name/"runs").glob("turn-*")
        row = verify(turn,*task)
        require(row["model"]=="nemotron-bolt-n1x","model")
        row["thread_sha"] = digest(row.pop("thread").encode())
        row["sse_sha"] = digest(next((turn/"streams").glob("*/upstream.sse")).read_bytes())
        row["input_sha"] = fingerprint(task)
        store(out/f"trial-{i:03}.json",row,writing)
        rows.append(row)
    card = dict(lock=lock,rows=rows)
    if source is None:
        reconstruct(card)
    else:
        compare(parent,card)
    store(out/"card.json",card,writing)
    print("verified",len(rows))


if __name__=="__main__":
    require(len(sys.argv) in (3,4),"run|audit OUT [BOLT_CARD]")
    main(sys.argv[1],Path(sys.argv[2]).resolve(),Path(sys.argv[3]) if len(sys.argv)==4 else None)
