"""Run once from clean UAEA root. Model actions alone drive later prompts."""
import os
from pathlib import Path
import subprocess
import sys
from trajectory import ROOT, TOTAL, PAIRS, schedule, stream, fingerprint
from receipt import verify, require, digest
from experiment import HEAD
import rtx
sys.path.insert(0, str(Path(__file__).resolve().parent.parent/"transfer_v2"))
from run5090 import store


def main(mode,out):
    require(mode in ("run","audit") and sys.flags.dont_write_bytecode and not sys.flags.optimize,"mode")
    require(not out.is_relative_to(Path.cwd()) and "real-user" not in out.parts,"out")
    rtx.check_baseline(HEAD)
    os.umask(0o077)
    writing = mode=="run"
    if writing:
        out.mkdir(parents=True)
    files = [Path(__file__),Path(__file__).with_name("trajectory.py"),ROOT/"rtx.py",ROOT/"stage.py",ROOT/"receipt.py"]
    meta = dict(commit=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),
                plan=fingerprint([schedule(),PAIRS]),files={f.name:digest(f.read_bytes()) for f in files})
    store(out/"lock.json",meta,writing)
    rows = []
    inputs = []

    def tasks():
        for task in stream(rows):
            inputs.append(task)
            yield task

    def record(path,i):
        turn, = (path/"rehearsal-profiles"/f"r{i:02}"/"runs").glob("turn-*")
        row = verify(turn,*inputs[i])
        require(row["model"]=="gpt-oss-20b","model")
        row["thread_sha"] = digest(row.pop("thread").encode())
        row["sse_sha"] = digest(next((turn/"streams").glob("*/upstream.sse")).read_bytes())
        row["input_sha"] = fingerprint(inputs[i])
        store(path/f"trial-{i:03}.json",row,writing)
        rows.append(row)
        if len(rows)%16==0:
            print("verified",len(rows),flush=True)

    if writing:
        sys.path.insert(0,str(Path.cwd()/"scripts"))
        import h3_harness_interactive_repl as repl
        import rtx5090d_repl as managed
        require(rtx.launch(repl,managed,out,tasks(),record)==0,"service")
    else:
        for i,_ in enumerate(tasks()):
            record(out,i)
    require(len(rows)==TOTAL,"incomplete")
    for key in ("wire_sha","thread_sha","sse_sha"):
        require(len({r[key] for r in rows})==TOTAL,key)
    for key in ("params_sha","tools_sha","position"):
        require(len({r[key] for r in rows})==1,key)
    store(out/"card.json",dict(lock=meta,rows=rows),writing)
    print("verified all",len(rows),meta["plan"])


if __name__=="__main__":
    main(sys.argv[1],Path(sys.argv[2]).resolve())
