"""N1X companion for the previously 5090D-only synthetic 270-task extension."""
import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent/"continuity_v3"))
from bolt import connect, send
from live import store
from experiment import HEAD, read
from receipt import verify, require, digest
from rtx import check_baseline

PLAN = "e7ace652244b740c3cbef5742b8de48973c98877fb652a2b10f66f28ade18016"


def main(mode, extension, out):
    require(sys.flags.dont_write_bytecode and not sys.flags.optimize, "use python3 -B")
    require(mode in ("check","run","audit"), "mode")
    require(not out.is_relative_to(Path.cwd()) and "real-user" not in out.parts, "isolated output")
    os.umask(0o077)
    check_baseline(HEAD)
    raw = (extension/"daily/plan.json").read_bytes()
    require(digest(raw)==PLAN, "frozen inputs")
    spec = json.loads(raw)
    require(len(spec["tasks"])==len(spec["labels"])==270, "count")
    sys.path.insert(0,str(extension))
    from gpu_cases import plan, scenarios, score
    require(json.loads(json.dumps(list(plan())))==list(map(list,zip(spec["tasks"],spec["labels"]))),"generator")
    if mode=="check":
        print("270 frozen tasks verified; no inference")
        return
    writing=mode=="run"
    if writing:
        out.mkdir(parents=True)
        pilot,guard=connect(out)
    rows=[]
    for i,task in enumerate(spec["tasks"]):
        name=f"r{i:02}"
        if writing:
            send(pilot,guard,out,name,task)
        turn,=(out/"rehearsal-profiles"/name/"runs").glob("turn-*")
        row=verify(turn,*task)
        require(row["model"]=="nemotron-bolt-n1x","model")
        row["thread_sha"]=digest(row.pop("thread").encode())
        row["sse_sha"]=digest(next((turn/"streams").glob("*/upstream.sse")).read_bytes())
        row["label"]=spec["labels"][i]
        store(out/f"trial-{i:03}.json",row,writing)
        rows.append(row)
    for k in ("thread_sha","wire_sha","sse_sha"):
        require(len({x[k] for x in rows})==270,k)
    for k in ("params_sha","tools_sha","position"):
        require(len({x[k] for x in rows})==1,k)
    scenes={s["id"]:s for s in scenarios()}
    for row in rows:
        row["verdict"]=score(scenes[row["label"][0]],row["answer"])
    store(out/"card.json",dict(plan=PLAN,rows=rows),writing)
    print("verified",len(rows))


if __name__=="__main__":
    main(sys.argv[1],Path(sys.argv[2]).resolve(),Path(sys.argv[3]).resolve())
