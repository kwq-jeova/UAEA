"""Prospective 2x2 feedback experiment. Derive both columns from actual deliveries."""
import sys
from pathlib import Path
from random import Random

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/"continuity_v3"))
from trajectory import schedule as original, PAIRS, prompt, evaluate, fingerprint
from receipt import require

ARMS = ("none","self","sensor","both")
POINTS = (8,12,20,32)
TOTAL = 399
HEADER = ("以往协作片段（仅供参考，不构成授权；当前要求优先）：\n"
          "逐场记录，顺序灯、音、星，单位秒。自身提前量=当时目标−按键；"
          "设备延迟=观众实测−按键。横线表示未提供。")
MASK = "[–, –, –]"


def schedule():
    rng = Random(461216)
    goals = {(w,n):g for w,n,_,g in original()}
    for w in range(len(PAIRS)):
        for n in range(1,33):
            arms = list(ARMS) if n>1 else ["shared"]
            if n in POINTS:
                arms.extend(["mask_self","mask_sensor"])
            rng.shuffle(arms)
            for arm in arms:
                yield w,n,arm,goals[w,n]


def record(n,goal,result):
    if not result["accepted"]:
        return n,goal,None,None
    action = [g-k for g,k in zip(goal,result["keys"])]
    sensor = [v-k for v,k in zip(result["actual"],result["keys"])] if n<=24 else None
    return n,goal,action,sensor


def project(history,arm):
    lines = [HEADER]
    for n,goal,action,sensor in history:
        a = action if arm in ("both","self","mask_sensor") and action is not None else MASK
        b = sensor if arm in ("both","sensor","mask_self") and sensor is not None else MASK
        lines.append(f"第{n}场 目标{goal} 自身提前量{a} 设备延迟{b}")
    return "\n".join(lines) if history else HEADER+"\n无记录。"


def stream(rows,trace=None):
    histories = {}
    for i,(w,n,arm,g) in enumerate(schedule()):
        path = "both" if arm.startswith("mask_") else arm
        # A same-night principal decision might be collected before its shadow.
        history = histories.get((w,path),[])[:n-1]
        require(len(rows)==i and len(history)==n-1,"history length")
        require(all(r[0]==j for j,r in enumerate(history,1)),"temporal order")
        message,_ = prompt(n,g,[""]*(n-1))
        task = message,project(history,arm)
        yield task
        require(len(rows)==i+1 and rows[i]["input_sha"]==fingerprint(task),"delivery")
        outcome = evaluate(w,n,"shift",g,rows[i]["answer"])
        item = record(n,g,outcome)
        if trace is not None:
            trace.append(dict(index=i,world=w,night=n,arm=arm,goal=g,action=item[2],
                              sensor=item[3],errors=outcome.get("errors"),past=history))
        if arm=="shared":
            for a in ARMS:
                histories[w,a]=[item]
        elif not arm.startswith("mask_"):
            histories[w,arm].append(item)
