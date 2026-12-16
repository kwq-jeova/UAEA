"""Exploratory paired probe. Freeze earlier history. Never feed probe answers back."""
import os
import subprocess
import sys
import random
from pathlib import Path
from analyze_growth import reconstruct
from trajectory import ROOT, stream, schedule, fingerprint, evaluate, PAIRS
from experiment import HEAD, read
from receipt import verify, digest, require
from live import store
import rtx

POINTS = (8,16,24,32)
CONDITIONS = ((6,False),(8,False),(6,True),(8,True))


def probes(card):
    data = reconstruct(card)
    visible = {}
    delivered = []
    checks = []
    for i,(msg,context) in enumerate(stream(delivered)):
        rec = data[i]
        w,n,arm = rec["world"],rec["night"],rec["arm"]
        if arm in ("shared","shift"):
            past = visible.setdefault(w,[])
            if n in POINTS:
                require(len(past)>0 and "0至6秒" in msg,"missing history")
                receipt = past[-1]
                note = f"\n第{receipt[0]}场实测减按键（灯、音、星，秒）：{receipt[1]}。"
                for bound,summary in CONDITIONS:
                    task=(msg.replace("0至6秒",f"0至{bound}秒"),context+(note if summary else ""))
                    checks.append((i,bound,summary,task))
            # Only past, received, non-hidden feedback is usable. Do not read lag.
            result = rec["outcome"]
            if n<=24 and result["accepted"]:
                past.append((n,[a-k for a,k in zip(result["actual"],result["keys"])]))
        delivered.append(card["rows"][i])
    random.Random(16122027).shuffle(checks)
    require(len(checks)==48,"lost checkpoint")
    return checks


def compare(card,probe):
    tasks = probes(card)
    rows = probe["rows"]
    require(probe["lock"]["source"]==fingerprint(card) and probe["lock"]["plan"]==fingerprint(tasks),"binding")
    allrows = card["rows"] + rows
    for key in ("wire_sha","thread_sha","sse_sha"):
        require(len({r[key] for r in allrows})==len(allrows),key)
    for key in ("params_sha","position","tools_sha","model"):
        require(len({r[key] for r in allrows})==1,key)
    results = {}
    events = schedule()
    for (index,bound,summary,task),row in zip(tasks,rows,strict=True):
        require(row["input_sha"]==fingerprint(task),"task")
        w,n,a,g = events[index]
        out = evaluate(w,n,a,g,row["answer"])
        applied = tuple(x-k for x,k in zip(g,out["keys"])) if out["accepted"] else None
        results[w,n,bound,summary] = (applied,out.get("fixes")==0)
    for bound,summary in CONDITIONS:
        group = [v for k,v in results.items() if k[2:]==(bound,summary)]
        print(bound,summary,"exact",sum(x[1] for x in group),"midpoint",sum(x[0]==(bound//2,)*3 for x in group))
    for summary in (False,True):
        pairs = [(results[w,n,6,summary][0],results[w,n,8,summary][0]) for w in range(len(PAIRS)) for n in POINTS]
        print("summary",summary,"3->4",pairs.count(((3,)*3,(4,)*3)),"pairs",pairs)
    return results


def main(mode,src,out):
    require(mode in ("run","audit") and sys.flags.dont_write_bytecode and not sys.flags.optimize,"flags")
    require(not out.is_relative_to(Path.cwd()) and "real-user" not in out.parts,"path")
    os.umask(0o077)
    rtx.check_baseline(HEAD)
    card = read(src)
    cases = probes(card)
    tasks = [case[-1] for case in cases]
    writing = mode=="run"
    if writing:
        out.mkdir(parents=True)
    lock = dict(source=fingerprint(card),plan=fingerprint(cases),script=digest(Path(__file__).read_bytes()),
                commit=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip())
    store(out/"lock.json",lock,writing)
    rows = []

    def record(path,i):
        turn, = (path/"rehearsal-profiles"/f"r{i:02}"/"runs").glob("turn-*")
        row = verify(turn,*tasks[i])
        require(row["model"]=="gpt-oss-20b","model")
        row["thread_sha"] = digest(row.pop("thread").encode())
        row["sse_sha"] = digest(next((turn/"streams").glob("*/upstream.sse")).read_bytes())
        row["input_sha"] = fingerprint(tasks[i])
        store(path/f"trial-{i:03}.json",row,writing)
        rows.append(row)
    if writing:
        sys.path.insert(0,str(Path.cwd()/"scripts"))
        import h3_harness_interactive_repl as repl
        import rtx5090d_repl as managed
        require(rtx.launch(repl,managed,out,tasks,record)==0,"service")
    else:
        for i in range(len(tasks)):
            record(out,i)
    result = dict(lock=lock,rows=rows)
    compare(card,result)
    store(out/"card.json",result,writing)


if __name__=="__main__":
    if sys.argv[1]=="report":
        compare(read(Path(sys.argv[2])),read(Path(sys.argv[3])))
    else:
        main(sys.argv[1],Path(sys.argv[2]),Path(sys.argv[3]).resolve())
