"""Isolated one-shot Daily runs and raw transport audits, no inference substitutions."""
import os
import sys
from pathlib import Path
import subprocess
from factorial import HERE, PAIRS, TOTAL, schedule, stream, fingerprint
from receipt import digest, require, verify
from experiment import HEAD
import rtx
from live import store


def validate(card):
    rows=card["rows"]
    require(card["lock"]["plan"]==fingerprint([list(schedule()),PAIRS]),"schedule")
    require(len(rows)==TOTAL,"incomplete card")
    for key in ("wire_sha","thread_sha","sse_sha"):
        require(len({r[key] for r in rows})==TOTAL,key)
    for key in ("params_sha","tools_sha","position","model"):
        require(len({r[key] for r in rows})==1,key)
    require(rows[0]["model"] in ("gpt-oss-20b","nemotron-bolt-n1x"),"model")
    prefix,trace=[],[]
    for i,_ in enumerate(stream(prefix,trace)):
        prefix.append(rows[i])
    require(len(trace)==TOTAL,"trace")
    return trace


def main(mode,out,device):
    require(mode in ("run","audit") and device in ("rtx","bolt"),"mode")
    require(sys.flags.dont_write_bytecode and not sys.flags.optimize,"python3 -B")
    require(not out.is_relative_to(Path.cwd()) and "real-user" not in out.parts,"path")
    os.umask(0o077)
    rtx.check_baseline(HEAD)
    writing=mode=="run"
    files=[Path(__file__),HERE/"factorial.py",HERE.parent/"continuity_v3/trajectory.py",
           Path(rtx.__file__),Path(rtx.__file__).with_name("receipt.py"),Path(rtx.__file__).with_name("stage.py")]
    meta=dict(commit=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),
              device=device,plan=fingerprint([list(schedule()),PAIRS]),
              files={f.name:digest(f.read_bytes()) for f in files})
    if writing:
        out.mkdir(parents=True)
    store(out/"lock.json",meta,writing)
    rows,inputs=[],[]

    def tasks():
        for task in stream(rows):
            inputs.append(task)
            yield task

    def record(path,i):
        turn,=(path/"rehearsal-profiles"/f"r{i:02}"/"runs").glob("turn-*")
        row=verify(turn,*inputs[i])
        require(row["model"]==("gpt-oss-20b" if device=="rtx" else "nemotron-bolt-n1x"),"model")
        row["thread_sha"]=digest(row.pop("thread").encode())
        row["sse_sha"]=digest(next((turn/"streams").glob("*/upstream.sse")).read_bytes())
        row["input_sha"]=fingerprint(inputs[i])
        store(path/f"trial-{i:03}.json",row,writing)
        rows.append(row)
        if len(rows)%32==0:
            print("verified",len(rows),flush=True)

    if writing and device=="rtx":
        sys.path.insert(0,str(Path.cwd()/"scripts"))
        import h3_harness_interactive_repl as repl
        import rtx5090d_repl as managed
        require(rtx.launch(repl,managed,out,tasks(),record)==0,"service")
    else:
        if writing:
            from bolt import connect,send
            pilot,guard=connect(out)
        for i,task in enumerate(tasks()):
            if writing:
                send(pilot,guard,out,f"r{i:02}",task)
            record(out,i)
    card=dict(lock=meta,rows=rows)
    validate(card)
    store(out/"card.json",card,writing)
    print("verified all",len(rows),meta["plan"])


if __name__=="__main__":
    main(sys.argv[1],Path(sys.argv[2]).resolve(),sys.argv[3])
