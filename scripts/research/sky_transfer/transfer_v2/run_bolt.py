"""N1X only: use an existing, healthy Bolt B1 Guard. No lifecycle changes."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from analyze import LOCK, analyze
from design import ROOT, plan, fingerprint, grade
from experiment import HEAD
from receipt import digest, require, verify
from rtx import check_baseline
from run5090 import store


def main(mode, out):
    require(mode in ("run","audit") and sys.flags.dont_write_bytecode and not sys.flags.optimize, "mode / flags")
    require(not out.is_relative_to(Path.cwd()) and "real-user" not in out.parts, "output path")
    os.umask(0o077)
    check_baseline(HEAD)
    tasks = plan()
    require(fingerprint(tasks)==LOCK, "plan mismatch")
    writing = mode=="run"
    if writing:
        os.environ.update(UAEA_RUNTIME_BASE=str(out), UAEA_DAILY_ADAPTER="bolt-74b",
                          UAEA_LAUNCH_BUNDLE="bolt-64k-b1-launch", UAEA_WEB_ENV_FILE=str(out/"unused.web.env"))
        os.environ.pop("SERPAPI_KEY",None)
        sys.path[:0]=[str(ROOT.parent/"daily"),str(ROOT.parents[1])]
        import pilot
        cfg=pilot.launch_config()
        require(pilot.B==out and pilot.ADAPTER=="bolt-74b" and cfg["context"]==65536
                and cfg["fixed_kv_bytes"]==8589934592 and cfg["model"]=="nemotron-bolt-n1x","B1 settings")
        guard=pilot.auto_guard()
        out.mkdir(parents=True)
    meta=dict(commit=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),
              plan=LOCK,files={f.name:digest(f.read_bytes()) for f in
              (Path(__file__),Path(__file__).with_name("design.py"),ROOT/"receipt.py")})
    store(out/"lock.json",meta,writing)
    rows=[]
    for i,task in enumerate(tasks):
        message,context=task["message"],task["context"]
        name=f"r{i:02}"
        if writing:
            path=out/name
            path.mkdir()
            (path/"message").write_text(message,encoding="utf8")
            (path/"context").write_text(context,encoding="utf8")
            capture=pilot.study.Capture
            original=capture.synchronized_projection

            def project(self,request,compact=False):
                q,detail=original(self,request,compact=compact)
                if not compact:
                    block=dict(role="developer",content=[dict(type="input_text",text=context)])
                    q=dict(q,input=[*q["input"],block])
                return q,detail

            argv=["--guard",str(guard),"--profile",name,"--rehearsal","--input-file",str(path/"message"),
                  "--goal-projection-mode","shadow_capture"]
            with patch.object(capture,"synchronized_projection",project):
                require(pilot.main(argv) in (None,0),"Daily failed")
        turn,=(out/"rehearsal-profiles"/name/"runs").glob("turn-*")
        row=verify(turn,message,context)
        require(row["model"]=="nemotron-bolt-n1x","model")
        row["thread_sha"]=digest(row.pop("thread").encode())
        row["sse_sha"]=digest(next((turn/"streams").glob("*/upstream.sse")).read_bytes())
        row["input_sha"]=fingerprint([message,context])
        row["verdict"]=grade(task,row["answer"])
        store(out/f"trial-{i:02}.json",row,writing)
        rows.append(row)
    card=dict(lock=meta,rows=rows)
    analyze(card)
    store(out/"card.json",card,writing)
    print("verified",len(rows),LOCK)


if __name__=="__main__":
    main(sys.argv[1],Path(sys.argv[2]).resolve())
