"""From a clean UAEA root: python3 -B scripts/research/sky_transfer/transfer_v2/run5090.py run NEW_DIR."""
import json
import os
import subprocess
import sys
from pathlib import Path
from design import plan, fingerprint, grade, ROOT
from receipt import verify, digest, require
from experiment import HEAD
import rtx


def store(path, data, writing):
    if writing:
        with path.open("x", encoding="utf8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    else:
        require(json.loads(path.read_bytes())==data, "artifact mismatch: "+path.name)


def main(mode, out):
    require(mode in ("run","audit") and sys.flags.dont_write_bytecode and not sys.flags.optimize, "mode / flags")
    require(not out.is_relative_to(Path.cwd()) and "real-user" not in out.parts, "output path")
    os.umask(0o077)
    rtx.check_baseline(HEAD)
    design = plan()
    tasks = [(t["message"], t["context"]) for t in design]
    writing = mode=="run"
    if writing:
        out.mkdir(parents=True)
    meta = dict(commit=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),
                plan=fingerprint(design), files={f.name:digest(f.read_bytes()) for f in
                (Path(__file__), Path(__file__).with_name("design.py"), ROOT/"rtx.py", ROOT/"receipt.py")})
    store(out/"lock.json",meta,writing)
    rows = []
    def record(path, i):
        turn, = (path/"rehearsal-profiles"/f"r{i:02}"/"runs").glob("turn-*")
        row = verify(turn,*tasks[i])
        require(row["model"]=="gpt-oss-20b", "model")
        row["thread_sha"] = digest(row.pop("thread").encode())
        row["sse_sha"] = digest(next((turn/"streams").glob("*/upstream.sse")).read_bytes())
        row["input_sha"] = fingerprint(tasks[i])
        row["verdict"] = grade(design[i],row["answer"])
        store(path/f"trial-{i:02}.json",row,writing)
        rows.append(row)
    if writing:
        sys.path.insert(0,str(Path.cwd()/"scripts"))
        import h3_harness_interactive_repl as repl
        import rtx5090d_repl as managed
        require(rtx.launch(repl,managed,out,tasks,record)==0,"launch")
    else:
        for i in range(len(tasks)):
            record(out,i)
    require(len(rows)==len(tasks)==96, "count")
    for field in ("thread_sha","wire_sha","sse_sha","input_sha"):
        require(len({r[field] for r in rows})==96,field)
    for field in ("params_sha","tools_sha","position"):
        require(len({r[field] for r in rows})==1,field)
    store(out/"card.json",dict(lock=meta,rows=rows),writing)
    print("verified",len(rows),meta["plan"])


if __name__=="__main__":
    main(sys.argv[1],Path(sys.argv[2]).resolve())
