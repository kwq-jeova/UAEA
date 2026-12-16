"""Reconstruct and score observed trajectories. No policy or imputed actions."""
import sys
from pathlib import Path
from statistics import mean
from trajectory import TOTAL, PAIRS, ARMS, schedule, stream, fingerprint, evaluate, lag
from receipt import require
from experiment import read

LOCK = "64c964f5f21fd078a51da566f106e62e17186c98b417cba957793faa7fe08d6e"
PERIODS = ((1,8),(9,16),(17,24),(25,32))


def reconstruct(card):
    tasks = schedule()
    require(card["lock"]["plan"]==fingerprint([tasks,PAIRS])==LOCK, "design")
    rows = card["rows"]
    require(len(rows)==TOTAL==len(tasks), "count")
    for key in ("wire_sha","thread_sha","sse_sha"):
        require(len({r[key] for r in rows})==TOTAL,key)
    for key in ("model","params_sha","tools_sha","position"):
        require(len({r[key] for r in rows})==1,key)
    require(rows[0]["model"] in ("gpt-oss-20b","nemotron-bolt-n1x"),"model")
    prefix = []
    scored = []
    for i,task in enumerate(stream(prefix)):
        r = rows[i]
        prefix.append(r)
        world,night,arm,goal = tasks[i]
        outcome = evaluate(world,night,arm,goal,r["answer"])
        scored.append(dict(index=i,world=world,night=night,arm=arm,goal=goal,
                           lag=lag(world,night,arm),outcome=outcome))
    require(len(scored)==TOTAL,"incomplete replay")
    return scored


def select(rows,arm,lo,hi,world=None):
    return [r for r in rows if r["arm"]==arm and lo<=r["night"]<=hi
            and (world is None or r["world"]==world)]


def avg(data):
    return round(mean(data),4) if data else None


def metrics(rows):
    accepted = [r for r in rows if r["outcome"]["accepted"]]
    changing,controls,errors = [],[],[]
    prior = 0
    for r in accepted:
        w,n = r["world"],r["night"]
        err = r["outcome"]["errors"]
        changing.append(abs(err[w]))
        controls.extend(abs(x) for j,x in enumerate(err) if j!=w)
        errors.extend(map(abs,err))
        if r["arm"]=="shift" and 9<=n<=24:
            applied = r["goal"][w]-r["outcome"]["keys"][w]
            prior += int(applied==PAIRS[w][int(n>16)][w])
    return dict(n=len(rows),reject=len(rows)-len(accepted),exact=sum(not r["outcome"]["fixes"] for r in accepted),
                mae=avg(errors),focus=avg(changing),other=avg(controls),previous_match=prior)


def report(card):
    rows = reconstruct(card)
    print(card["rows"][0]["model"],"unique deliveries",len(rows))
    for lo,hi in PERIODS:
        for arm in (("shared","blind") if lo==1 else ARMS):
            group = select(rows,arm,lo,hi)
            a,b = [metrics(select(rows,arm,start,start+3)) for start in (lo,lo+4)]
            print(lo,arm,metrics(group),"early/late MAE",a["mae"],b["mae"],
                  "focus",a["focus"],b["focus"])
    for w in range(len(PAIRS)):
        print("world",w)
        for arm in ("shared",*ARMS):
            group = select(rows,arm,1,32,w)
            print(arm,"signed focus", [r["outcome"].get("errors",[None]*3)[w] for r in group],
                  "final MAE",metrics(select(rows,arm,25,32,w))["mae"])
    return rows


if __name__=="__main__":
    for path in sys.argv[1:]:
        report(read(Path(path)))
